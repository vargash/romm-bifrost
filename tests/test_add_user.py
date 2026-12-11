"""Adding a user from the GUI, and the screens that drive it."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from bifrost import add_user
from bifrost.add_user import AddedUser
from bifrost.config import AppConfig
from bifrost.device_auth import DeviceAuthRequest, DeviceAuthResult
from bifrost.errors import ApiError
from bifrost.gui.inputs import Action, Event
from bifrost.gui.users_screen import AddUserScreen, ManageUsersScreen, UserRow
from bifrost.profile_store import ProfileCredentials, list_profiles, load_profile, save_profile
from bifrost.users import RemovalResult, UnsentSavesError

REQUEST = DeviceAuthRequest("dc", "ABCD-1234", "http://r/d", "http://r/d?c=1", 600, 5)


def _wait(predicate: Any) -> None:
    for _ in range(200):
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_add_screen_shows_the_request_then_the_new_user() -> None:
    release = threading.Event()

    def finish(request: DeviceAuthRequest, cancel: threading.Event) -> AddedUser:
        release.wait(5)
        return AddedUser("anna", False)

    screen = AddUserScreen(lambda: REQUEST, finish, lambda url: [[True]])
    _wait(lambda: screen.state == "waiting")
    assert screen.request is REQUEST and screen.matrix == [[True]] and screen.busy
    assert screen.tick()
    release.set()
    _wait(lambda: screen.state == "done")
    assert screen.added == AddedUser("anna", False)
    screen.handle(Event(Action.ACCEPT))
    assert screen.done


def test_add_screen_reports_a_failure() -> None:
    def begin() -> DeviceAuthRequest:
        raise ApiError("RomM said no")

    screen = AddUserScreen(begin, lambda r, c: AddedUser("x", False), lambda url: None)
    _wait(lambda: screen.state == "failed")
    assert "RomM said no" in screen.message and not screen.busy


def test_add_screen_cancel_stops_the_wait() -> None:
    stopped = threading.Event()

    def finish(request: DeviceAuthRequest, cancel: threading.Event) -> AddedUser:
        cancel.wait(5)
        stopped.set()
        raise add_user.AddUserCancelled("Cancelled.")

    screen = AddUserScreen(lambda: REQUEST, finish, lambda url: None)
    _wait(lambda: screen.state == "waiting")
    screen.handle(Event(Action.BACK))
    assert screen.done
    assert stopped.wait(2)


def _fake_romm(monkeypatch: pytest.MonkeyPatch, username: str, token: str, token_id: int) -> None:
    result = DeviceAuthResult(token, "dev-" + token, [], None, token_id)
    monkeypatch.setattr(add_user, "wait_for_approval", lambda *a, **k: result)

    class Client:
        def __init__(self, *a: Any, **k: Any) -> None: ...
        def __enter__(self) -> Client:
            return self

        def __exit__(self, *a: Any) -> None: ...
        def current_user(self) -> dict[str, Any]:
            return {"id": 7, "username": username}

    monkeypatch.setattr(add_user, "RommApiClient", Client)
    monkeypatch.setattr(add_user, "refresh_avatar", lambda *a, **k: None)


def _config(tmp_path: Path) -> tuple[Path, AppConfig]:
    path = tmp_path / "config.toml"
    config = AppConfig.model_validate({"romm": {"url": "http://romm.test"}})
    return path, config


def test_finish_stores_the_profile_named_after_the_romm_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, config = _config(tmp_path)
    _fake_romm(monkeypatch, "Anna", "rmm_a", 11)

    added = add_user.finish(path, config, REQUEST, threading.Event())

    assert added == AddedUser("anna", False)
    stored = load_profile(path, "anna")
    assert (stored.client_token, stored.token_id) == ("rmm_a", 11)


def test_finish_replacing_a_user_revokes_the_old_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, config = _config(tmp_path)
    save_profile(path, "anna", ProfileCredentials("rmm_old", "dev-old", 5))
    _fake_romm(monkeypatch, "anna", "rmm_new", 12)
    revoked: list[Any] = []
    monkeypatch.setattr(add_user, "revoke_or_owe", lambda cp, owed: revoked.append(owed) or True)

    added = add_user.finish(path, config, REQUEST, threading.Event())

    assert added.replaced and list_profiles(path) == ["anna"]
    assert load_profile(path, "anna").client_token == "rmm_new"
    assert [owed.token_id for owed in revoked] == [5]


def _rows() -> tuple[UserRow, ...]:
    return (UserRow("anna", playing=True), UserRow("luca", queued=2))


def test_manage_refuses_the_user_playing_and_removes_another_after_confirming() -> None:
    removed: list[tuple[str, bool]] = []
    rows = [_rows()]

    def remove(name: str, discard: bool) -> RemovalResult:
        removed.append((name, discard))
        rows[0] = (UserRow("anna", playing=True),)
        return RemovalResult(None, 0, True)

    screen = ManageUsersScreen(lambda: rows[0], remove)
    screen.handle(Event(Action.ACCEPT))
    assert screen.state == "list" and "Playing now" in screen.message
    screen.handle(Event(Action.DOWN))
    screen.handle(Event(Action.ACCEPT))
    assert screen.state == "confirm" and screen.choice == 0
    screen.handle(Event(Action.ACCEPT))  # the safe button
    assert screen.state == "list" and not removed
    screen.handle(Event(Action.ACCEPT))
    screen.handle(Event(Action.RIGHT))
    screen.handle(Event(Action.ACCEPT))
    _wait(screen.tick)
    assert removed == [("luca", False)] and screen.removed and screen.state == "result"
    assert len(screen.rows) == 1


def test_manage_offers_to_discard_unsent_saves() -> None:
    calls: list[bool] = []

    def remove(name: str, discard: bool) -> RemovalResult:
        calls.append(discard)
        if not discard:
            raise UnsentSavesError(2, name, " (offline)")
        return RemovalResult(None, 2, False)

    screen = ManageUsersScreen(_rows, remove)
    screen.handle(Event(Action.DOWN))
    screen.handle(Event(Action.ACCEPT))
    screen.handle(Event(Action.RIGHT))
    screen.handle(Event(Action.ACCEPT))
    _wait(screen.tick)
    assert screen.state == "unsent" and screen.unsent == 2 and screen.choice == 0
    screen.handle(Event(Action.RIGHT))
    screen.handle(Event(Action.ACCEPT))
    _wait(screen.tick)
    assert calls == [False, True] and "later sync" in screen.message


def test_new_screens_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    pygame = pytest.importorskip("pygame")
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    pygame.init()
    try:
        from bifrost.gui import app

        surface = pygame.display.set_mode((1280, 720))
        fonts = app._Fonts(
            app.UiFont(pygame, 64),
            app.UiFont(pygame, 38),
            app.UiFont(pygame, 28),
            app.UiFont(pygame, 22),
            app.UiFont(pygame, 22, monospace=True),
        )
        add = AddUserScreen(
            lambda: REQUEST,
            lambda r, c: c.wait(5) and AddedUser("a", False),
            lambda u: [[True, False], [False, True]],
        )
        _wait(lambda: add.state == "waiting")
        manage = ManageUsersScreen(_rows, lambda n, d: RemovalResult(None, 0, True))
        for state in (add, manage):
            app._draw(pygame, surface, fonts, state, app._Layout())
        manage.handle(Event(Action.DOWN))
        manage.handle(Event(Action.ACCEPT))
        layout = app._Layout()
        app._draw(pygame, surface, fonts, manage, layout)
        add.shutdown()
    finally:
        pygame.quit()

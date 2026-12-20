from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from bifrost.api.client import RommApiClient
from bifrost.avatars import avatar_file, refresh_avatar
from bifrost.config import AppConfig, EmudeckConfig, RommConfig, save_config
from bifrost.gui.catalog import user_cards
from bifrost.outbox import outbox_root, switch_profile
from bifrost.profile_store import (
    ProfileCredentials,
    active_profile,
    save_profile,
    set_active_profile,
)

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360f8cfc0f01f0005000201a5f645400000000049454e44ae426082"
)


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    save_config(
        AppConfig(
            romm=RommConfig(url="http://romm.local", client_token="", device_id=""),
            emudeck=EmudeckConfig(saves_path=str(tmp_path / "saves")),
        ),
        path,
    )
    save_profile(path, "anna", ProfileCredentials("rmm_a", "d1"))
    save_profile(path, "luca", ProfileCredentials("rmm_l", "d2"))
    set_active_profile(path, "anna")
    return path


def test_cards_mark_the_active_user_and_queued_saves(config_path: Path) -> None:
    queued = outbox_root(config_path, "luca") / "retroarch/saves/Mario.sav"
    queued.parent.mkdir(parents=True)
    queued.write_bytes(b"x")

    cards = {card.key: card for card in user_cards(config_path)}

    assert list(cards) == ["anna", "luca"]
    assert cards["anna"].playing and cards["anna"].queued == 0
    assert not cards["luca"].playing and cards["luca"].queued == 1
    assert cards["luca"].picture is None


def test_picker_moves_over_users_then_actions_and_opens_the_focused_one() -> None:
    from bifrost.gui.inputs import Action, Event
    from bifrost.gui.picker import PickerAction, PickerScreen, UserCard

    users = (UserCard("a", "a"), UserCard("b", "b", playing=True), UserCard("c", "c"))
    actions = (PickerAction("add", "Add user", "plus"), PickerAction("off", "Power off", "power"))
    picker = PickerScreen(users, actions)

    assert (picker.row, picker.index) == (0, 1)  # starts on the user playing
    for action in (Action.LEFT, Action.LEFT, Action.RIGHT):  # clamps at the ends
        picker.handle(Event(action))
    assert picker.index == 1
    picker.handle(Event(Action.DOWN))
    picker.handle(Event(Action.RIGHT))
    picker.handle(Event(Action.CONFIRM))
    assert picker.opened == "off"
    picker.handle(Event(Action.UP))
    assert (picker.row, picker.index) == (0, 1)
    picker.opened = None
    picker.handle(Event(Action.ACCEPT))
    assert picker.opened == "b"
    picker.handle(Event(Action.BACK))
    assert picker.done
    picker.focus(3)  # by position in drawing order: users first, then actions
    assert (picker.row, picker.index) == (1, 0)


def test_picker_without_actions_ignores_down() -> None:
    from bifrost.gui.inputs import Action, Event
    from bifrost.gui.picker import PickerScreen, UserCard

    picker = PickerScreen((UserCard("a", "a"),))
    picker.handle(Event(Action.DOWN))

    assert picker.row == 0


def test_switch_without_sending_only_moves_files_locally(config_path: Path, tmp_path: Path) -> None:
    save = tmp_path / "saves/retroarch/saves/Mario.sav"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"anna")

    result = switch_profile(config_path, "luca", send=False)

    assert result.changed and result.sent is None and result.send_error is None
    assert active_profile(config_path) == "luca"
    assert not save.exists()
    assert (outbox_root(config_path, "anna") / "retroarch/saves/Mario.sav").read_bytes() == b"anna"


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = RommApiClient.__init__

    def init(self: RommApiClient, config: Any, **kwargs: Any) -> None:
        real(self, config, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(RommApiClient, "__init__", init)


def test_refresh_avatar_stores_the_picture_of_the_user(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": 7, "username": "anna"})
        if request.url.path == "/api/users/7/avatar":
            return httpx.Response(200, content=PNG)
        return httpx.Response(404)

    _patch_client(monkeypatch, handler)

    assert refresh_avatar(config_path, "anna") is True
    path = avatar_file(config_path, "anna")
    assert path is not None and path.read_bytes() == PNG
    assert avatar_file(config_path, "luca") is None


def test_refresh_avatar_downloads_again_only_when_the_user_changed(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"updated_at": "t1", "image": PNG, "downloads": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": 7, "updated_at": state["updated_at"]})
        state["downloads"] += 1
        return httpx.Response(200, content=state["image"])

    _patch_client(monkeypatch, handler)

    assert refresh_avatar(config_path, "anna") is True
    assert refresh_avatar(config_path, "anna") is True
    assert state["downloads"] == 1

    state.update(updated_at="t2", image=PNG + b"new")
    assert refresh_avatar(config_path, "anna") is True
    path = avatar_file(config_path, "anna")
    assert state["downloads"] == 2 and path is not None and path.read_bytes() == PNG + b"new"


def test_refresh_avatar_drops_the_picture_when_the_user_has_none(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = config_path.parent / "profiles/anna/avatar"
    stored.write_bytes(PNG)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": 7, "username": "anna"})
        return httpx.Response(404, json={"detail": "no avatar"})

    _patch_client(monkeypatch, handler)

    assert refresh_avatar(config_path, "anna", force=True) is False
    assert not stored.exists()


def test_refresh_avatar_keeps_the_stored_one_when_romm_is_down(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = config_path.parent / "profiles/anna/avatar"
    stored.write_bytes(PNG)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    _patch_client(monkeypatch, handler)

    assert refresh_avatar(config_path, "anna", force=True) is True
    assert stored.read_bytes() == PNG


def test_picker_renders_with_pictures_actions_and_more_users_than_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pygame = pytest.importorskip("pygame")
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    pygame.init()
    try:
        from bifrost.gui import app
        from bifrost.gui.picker import PickerAction, PickerScreen, UserCard

        picture = tmp_path / "avatar"
        picture.write_bytes(PNG)
        users = (UserCard("anna", "anna", True, 0, picture),) + tuple(
            UserCard(f"u{i}", f"user{i}", queued=i) for i in range(6)
        )
        actions = (PickerAction("off", "Power off", "power", "danger"),)
        surface = pygame.display.set_mode((1280, 720))
        fonts = app._Fonts(
            app.UiFont(pygame, 64),
            app.UiFont(pygame, 38),
            app.UiFont(pygame, 28),
            app.UiFont(pygame, 22),
            app.UiFont(pygame, 22, monospace=True),
        )
        picker = PickerScreen(users, actions)
        for index in (0, 6):
            picker.focus(index)
            layout = app._Layout()
            app._draw(pygame, surface, fonts, picker, layout)
            assert len(layout.tiles) == len(users) + len(actions)  # one hit area for each
        assert picker.last_user == 6
    finally:
        pygame.quit()


def _session(config_path: Path, *args: str) -> Any:
    from click.testing import CliRunner

    from bifrost.cli import main

    return CliRunner().invoke(main, ["session", "start", "--config", str(config_path), *args])


def _fake_picker(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> list[dict[str, Any]]:
    from bifrost.gui import app

    calls: list[dict[str, Any]] = []

    def run(config: Any, path: Path, **kwargs: Any) -> Any:
        calls.append(kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(app, "run", run)
    monkeypatch.setattr(app, "pygame_available", lambda: True)
    return calls


def test_session_start_shows_the_picker_and_reports_a_power_off(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_picker(monkeypatch, "poweroff")

    result = _session(config_path, "--with-power-off")

    assert result.exit_code == 10
    assert calls == [{"fullscreen": True, "pick_user": True, "power_off_tile": True}]


def test_session_start_exits_zero_after_a_choice(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_picker(monkeypatch, None)

    assert _session(config_path).exit_code == 0


def test_session_start_never_blocks_the_frontend(
    config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_picker(monkeypatch, RuntimeError("no display"))
    assert _session(config_path).exit_code == 0  # the picker crashed

    calls = _fake_picker(monkeypatch, None)
    (config_path.parent / "profiles/luca/profile.toml").unlink()  # one user left
    assert _session(config_path).exit_code == 0
    assert calls == []  # nobody to choose from: no screen


def _exec_spy(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    started: list[list[str]] = []
    monkeypatch.setattr("os.execvp", lambda file, args: started.append(list(args)))
    return started


def test_session_start_then_starts_the_frontend_after_a_choice(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_picker(monkeypatch, None)
    started = _exec_spy(monkeypatch)

    result = _session(config_path, "--then", '"/opt/es de/ES-DE.AppImage" --fullscreen')

    assert result.exit_code == 0
    assert started == [["/opt/es de/ES-DE.AppImage", "--fullscreen"]]


def test_session_start_then_runs_even_when_no_question_is_asked(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_picker(monkeypatch, None)
    started = _exec_spy(monkeypatch)
    (config_path.parent / "profiles/luca/profile.toml").unlink()  # one user left

    _session(config_path, "--then", "frontend --x")

    assert calls == [] and started == [["frontend", "--x"]]


def test_session_start_then_is_not_started_on_power_off(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_picker(monkeypatch, "poweroff")
    started = _exec_spy(monkeypatch)

    result = _session(config_path, "--with-power-off", "--then", "frontend")

    assert result.exit_code == 10 and started == []


def test_session_start_then_with_a_missing_command_fails_clearly(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_picker(monkeypatch, None)

    result = _session(config_path, "--then", "/nonexistent/frontend")

    assert result.exit_code == 2


def test_desktop_entry_is_written_quoted_and_removed(tmp_path: Path) -> None:
    from bifrost import session

    path = session.install(
        tmp_path, ["/opt/my tools/bifrost"], '"/opt/es de/ES-DE" --fullscreen', "ES-DE (user)", True
    )

    text = path.read_text(encoding="utf-8")
    assert (
        'Exec="/opt/my tools/bifrost" session start --then "\\"/opt/es de/ES-DE\\" --fullscreen"'
        in text
    )
    assert text.rstrip().endswith("Categories=Game;") and "--with-power-off" in text
    assert session.is_managed(path)
    assert session.remove(tmp_path) == path and session.remove(tmp_path) is None


def test_desktop_entry_never_replaces_or_removes_a_foreign_file(tmp_path: Path) -> None:
    from bifrost import session

    (tmp_path / session.ENTRY_NAME).write_text("mine", encoding="utf-8")

    with pytest.raises(session.DesktopEntryError):
        session.install(tmp_path, ["bifrost"], "frontend", "x")
    with pytest.raises(session.DesktopEntryError):
        session.remove(tmp_path)
    assert (tmp_path / session.ENTRY_NAME).read_text(encoding="utf-8") == "mine"

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from bifrost import revocation, users
from bifrost.api.client import RommApiClient
from bifrost.cli import EXIT_CONFIG_ERROR, EXIT_OK, main
from bifrost.config import AppConfig, EmudeckConfig, RommConfig, save_config
from bifrost.errors import ConfigError
from bifrost.outbox import FlushResult, outbox_root
from bifrost.profile_store import (
    ProfileCredentials,
    list_profiles,
    load_profile,
    save_profile,
    set_active_profile,
)
from bifrost.revocation import OwedRevocation, load_owed, pay_owed, revoke, revoke_or_owe

ITEM = OwedRevocation("http://romm.local", "rmm_luca", "dev-l", 55)


class FakeRomm:
    def __init__(self, status: int = 200, tokens: list[dict[str, Any]] | None = None) -> None:
        self.status = status
        self.tokens = tokens or []
        self.deleted: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/client-tokens":
            return httpx.Response(200, json=self.tokens)
        if request.method == "DELETE" and request.url.path.startswith("/api/client-tokens/"):
            self.deleted.append(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(self.status, json={})
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def _real_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bifrost.users.revoke_or_owe", revocation.revoke_or_owe)


_REAL_INIT = RommApiClient.__init__


def _serve(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = _REAL_INIT

    def init(self: RommApiClient, config: Any, **kwargs: Any) -> None:
        kwargs.pop("retry", None)
        real(self, config, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(RommApiClient, "__init__", init)


def test_revoke_deletes_the_token_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    romm = FakeRomm()
    _serve(monkeypatch, romm)

    assert revoke(ITEM) is True
    assert romm.deleted == ["55"]


@pytest.mark.parametrize("status", [404, 401])
def test_revoke_counts_an_already_gone_token_as_done(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    _serve(monkeypatch, FakeRomm(status=status))

    assert revoke(ITEM) is True


def test_revoke_without_an_id_uses_the_tokens_of_the_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    romm = FakeRomm(tokens=[{"id": 7, "device_id": "dev-l"}, {"id": 8, "device_id": "other"}])
    _serve(monkeypatch, romm)

    assert revoke(OwedRevocation("http://romm.local", "rmm_luca", "dev-l")) is True
    assert romm.deleted == ["7"]


def test_revoke_without_id_or_device_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    romm = FakeRomm(tokens=[{"id": 7, "device_id": None}])
    _serve(monkeypatch, romm)

    assert revoke(OwedRevocation("http://romm.local", "rmm_luca")) is True
    assert romm.deleted == []


def test_an_unreachable_romm_leaves_the_revocation_owed_until_a_later_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.toml"

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    _serve(monkeypatch, down)
    assert revoke_or_owe(config_path, ITEM) is False
    assert load_owed(config_path) == [ITEM]
    assert (config_path.parent / "owed-revocations.json").stat().st_mode & 0o077 == 0
    assert pay_owed(config_path) == (0, 1)

    romm = FakeRomm()
    _serve(monkeypatch, romm)
    assert pay_owed(config_path) == (1, 0)
    assert romm.deleted == ["55"] and load_owed(config_path) == []
    assert not (config_path.parent / "owed-revocations.json").exists()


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
    save_profile(path, "anna", ProfileCredentials("rmm_a", "d1", 11))
    save_profile(path, "luca", ProfileCredentials("rmm_luca", "dev-l", 55))
    set_active_profile(path, "anna")
    return path


def test_profile_keeps_the_token_id(config_path: Path) -> None:
    assert load_profile(config_path, "luca").token_id == 55
    save_profile(config_path, "old", ProfileCredentials("rmm_old", "d"))
    assert load_profile(config_path, "old").token_id is None


def _queue(config_path: Path) -> Path:
    saved = outbox_root(config_path, "luca") / "retroarch/saves/Mario.sav"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"x")
    return saved


def test_remove_user_sends_saves_revokes_the_login_and_forgets_the_profile(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = _queue(config_path)
    romm = FakeRomm()
    _serve(monkeypatch, romm)

    def sent(path: Path, name: str) -> FlushResult:
        saved.unlink()  # what a successful send does
        return FlushResult(1, 1, 0)

    monkeypatch.setattr(users, "flush_profile", sent)

    result = users.remove_user(config_path, "luca")

    assert result.revoked and result.discarded == 0 and result.sent == FlushResult(1, 1, 0)
    assert romm.deleted == ["55"]
    assert list_profiles(config_path) == ["anna"]


def test_remove_user_keeps_everything_when_saves_cannot_be_sent(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue(config_path)
    romm = FakeRomm()
    _serve(monkeypatch, romm)
    monkeypatch.setattr(users, "flush_profile", lambda *a, **k: FlushResult(1, 0, 1))

    with pytest.raises(ConfigError, match="could not be sent"):
        users.remove_user(config_path, "luca")

    assert romm.deleted == [] and "luca" in list_profiles(config_path)


def test_remove_user_can_discard_unsent_saves(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queue(config_path)
    romm = FakeRomm()
    _serve(monkeypatch, romm)
    monkeypatch.setattr(users, "flush_profile", lambda *a, **k: FlushResult(1, 0, 1))

    result = users.remove_user(config_path, "luca", discard_saves=True)

    assert result.discarded == 1 and romm.deleted == ["55"]
    assert list_profiles(config_path) == ["anna"]


def test_remove_user_offline_still_removes_and_owes_the_revocation(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    _serve(monkeypatch, down)

    result = users.remove_user(config_path, "luca")

    assert result.revoked is False
    assert list_profiles(config_path) == ["anna"]
    assert load_owed(config_path) == [OwedRevocation("http://romm.local", "rmm_luca", "dev-l", 55)]


def test_remove_user_refuses_the_active_user_before_doing_anything(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    romm = FakeRomm()
    _serve(monkeypatch, romm)

    with pytest.raises(ConfigError, match="active"):
        users.remove_user(config_path, "anna")

    assert romm.deleted == []


def test_cli_profile_remove_reports_the_outcome(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, FakeRomm())

    result = CliRunner().invoke(
        main, ["profile", "remove", "luca", "--yes", "--config", str(config_path)]
    )

    assert result.exit_code == EXIT_OK, result.output
    assert "removed" in result.output and "revoked" in result.output

    again = CliRunner().invoke(
        main, ["profile", "remove", "luca", "--yes", "--config", str(config_path)]
    )
    assert again.exit_code == EXIT_CONFIG_ERROR

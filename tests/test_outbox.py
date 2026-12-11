from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from bifrost import outbox
from bifrost.api.client import RetryConfig, RommApiClient
from bifrost.cli import EXIT_CONFIG_ERROR, EXIT_OK, main
from bifrost.config import AppConfig, EmudeckConfig, RommConfig, load_config, save_config
from bifrost.errors import NetworkError
from bifrost.outbox import FlushResult, flush, outbox_root, park, queued_files, restore
from bifrost.profile_store import (
    ProfileCredentials,
    active_profile,
    save_profile,
    set_active_profile,
)

SAVE = "retroarch/saves/Mario.sav"


def make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_anna", device_id="dev-a"),
        emudeck=EmudeckConfig(saves_path=str(tmp_path / "saves")),
    )


def put(root: Path, relative: str, data: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_park_copies_verifies_then_removes(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    saves = tmp_path / "saves"
    put(saves, SAVE, b"anna-data")
    outbox = tmp_path / "outbox"

    result = park(config, saves, outbox)

    assert (result.parked, result.kept) == (1, 0)
    assert not (saves / SAVE).exists()
    assert (outbox / SAVE).read_bytes() == b"anna-data"


def test_park_never_overwrites_an_older_queued_copy(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    saves, outbox = tmp_path / "saves", tmp_path / "outbox"
    put(outbox, SAVE, b"old")
    put(saves, SAVE, b"new")

    park(config, saves, outbox)

    assert (outbox / SAVE).read_bytes() == b"new"
    kept_old = [p for p in queued_files(outbox) if ".prev-" in p.name]
    assert len(kept_old) == 1 and kept_old[0].read_bytes() == b"old"


def test_restore_puts_files_back_and_skips_existing(tmp_path: Path) -> None:
    saves, outbox = tmp_path / "saves", tmp_path / "outbox"
    put(outbox, SAVE, b"queued")
    put(outbox, "retroarch/saves/Zelda.sav", b"zelda")
    put(saves, "retroarch/saves/Zelda.sav", b"someone-elses")

    result = restore(outbox, saves)

    assert (result.restored, result.kept) == (1, 1)
    assert (saves / SAVE).read_bytes() == b"queued"
    assert (saves / "retroarch/saves/Zelda.sav").read_bytes() == b"someone-elses"
    assert [p.name for p in queued_files(outbox)] == ["Zelda.sav"]


class FakeRomm:
    """Just enough RomM for one queued save: ROM 10, optional failing upload."""

    def __init__(self, fail_upload: bool = False) -> None:
        self.fail_upload = fail_upload
        self.saves: list[dict[str, Any]] = []
        self.completed = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/api/roms":
            return httpx.Response(
                200,
                json={"items": [{"id": 10, "name": "Mario", "fs_name": "Mario.zip"}], "total": 1},
            )
        if path == "/api/saves" and method == "GET":
            return httpx.Response(200, json=self.saves)
        if path == "/api/sync/negotiate":
            body = {
                "session_id": 7,
                "operations": [
                    {
                        "action": "upload",
                        "rom_id": 10,
                        "file_name": "Mario.sav",
                        "reason": "Save exists on client but not on server",
                    }
                ],
                "total_upload": 1,
                "total_download": 0,
                "total_conflict": 0,
                "total_no_op": 0,
            }
            return httpx.Response(200, json=body)
        if path == "/api/saves" and method == "POST":
            if self.fail_upload:
                return httpx.Response(500, json={"detail": "boom"})
            self.saves.append(
                {
                    "id": 99,
                    "rom_id": 10,
                    "file_name": "Mario.sav",
                    "updated_at": "2026-12-11T00:00:00Z",
                    "content_hash": hashlib.md5(b"anna-data").hexdigest(),
                }
            )
            return httpx.Response(200, json=self.saves[-1])
        if path == "/api/saves/99/track":
            return httpx.Response(200, json=self.saves[0])
        if "/api/sync/sessions/" in path:
            self.completed += 1
            return httpx.Response(
                200,
                json={
                    "session": {
                        "id": 7,
                        "device_id": "dev-a",
                        "user_id": 1,
                        "status": "completed",
                        "initiated_at": "2026-12-11T00:00:00Z",
                        "operations_planned": 1,
                        "operations_completed": 1,
                        "operations_failed": 0,
                        "created_at": "2026-12-11T00:00:00Z",
                        "updated_at": "2026-12-11T00:00:00Z",
                    }
                },
            )
        return httpx.Response(404, json={})


def test_flush_uploads_with_the_owners_login_and_empties_the_queue(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    outbox = tmp_path / "outbox"
    put(outbox, SAVE, b"anna-data")
    romm = FakeRomm()
    client = RommApiClient(config, transport=httpx.MockTransport(romm))

    result = flush(config, client, outbox)
    client.close()

    assert result == FlushResult(sent=1, cleared=1, remaining=0)
    assert queued_files(outbox) == []
    assert romm.completed == 1


def test_flush_keeps_the_file_when_the_upload_fails(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    outbox = tmp_path / "outbox"
    put(outbox, SAVE, b"anna-data")
    client = RommApiClient(
        config,
        retry=RetryConfig(attempts=1),
        transport=httpx.MockTransport(FakeRomm(fail_upload=True)),
    )

    result = flush(config, client, outbox)
    client.close()

    assert result.cleared == 0 and result.remaining == 1
    assert (outbox / SAVE).read_bytes() == b"anna-data"


@pytest.fixture
def two_users(tmp_path: Path) -> Path:
    config_path = tmp_path / "config.toml"
    save_config(make_config(tmp_path), config_path)  # the config.toml login is "default"
    save_profile(config_path, "luca", ProfileCredentials("rmm_luca", "dev-l"))
    return config_path


def test_switching_user_parks_the_old_users_saves_and_restores_the_new_ones(
    two_users: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saves = tmp_path / "saves"
    put(saves, SAVE, b"anna-data")
    put(outbox_root(two_users, "luca"), "retroarch/saves/Zelda.sav", b"luca-data")
    monkeypatch.setattr(outbox, "flush_profile", lambda *a, **k: FlushResult(1, 0, 1))

    result = CliRunner().invoke(main, ["profile", "use", "luca", "--config", str(two_users)])

    assert result.exit_code == EXIT_OK, result.output
    assert active_profile(two_users) == "luca"
    assert not (saves / SAVE).exists()  # anna's save left the shared folder
    assert (outbox_root(two_users, "default") / SAVE).read_bytes() == b"anna-data"
    assert (saves / "retroarch/saves/Zelda.sav").read_bytes() == b"luca-data"  # luca's came back
    assert queued_files(outbox_root(two_users, "luca")) == []


def test_switching_offline_leaves_everything_queued(
    two_users: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(tmp_path / "saves", SAVE, b"anna-data")

    def offline(*_: Any, **__: Any) -> FlushResult:
        raise NetworkError("no route")

    monkeypatch.setattr(outbox, "flush_profile", offline)

    result = CliRunner().invoke(main, ["profile", "use", "luca", "--config", str(two_users)])

    assert result.exit_code == EXIT_OK, result.output
    assert "stay queued" in result.output
    assert (outbox_root(two_users, "default") / SAVE).read_bytes() == b"anna-data"


def test_switch_is_undone_when_a_save_cannot_be_set_aside(
    two_users: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saves = tmp_path / "saves"
    put(saves, SAVE, b"anna-data")
    from bifrost.outbox import ParkResult

    monkeypatch.setattr(outbox, "park", lambda *a, **k: ParkResult(parked=0, kept=1))

    result = CliRunner().invoke(main, ["profile", "use", "luca", "--config", str(two_users)])

    assert result.exit_code == EXIT_CONFIG_ERROR
    assert active_profile(two_users) == "default"
    assert (saves / SAVE).read_bytes() == b"anna-data"


def test_switching_to_the_active_profile_does_nothing(two_users: Path, tmp_path: Path) -> None:
    put(tmp_path / "saves", SAVE, b"anna-data")
    set_active_profile(two_users, "default")

    result = CliRunner().invoke(main, ["profile", "use", "default", "--config", str(two_users)])

    assert result.exit_code == EXIT_OK and "unchanged" in result.output
    assert (tmp_path / "saves" / SAVE).exists()
    assert load_config(two_users).profile == "default"

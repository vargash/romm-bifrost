from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from bifrost.cli import EXIT_API_ERROR, EXIT_AUTH_ERROR, EXIT_CONFIG_ERROR, EXIT_OK, main
from bifrost.config import (
    AppConfig,
    EmudeckConfig,
    EsdeConfig,
    NasConfig,
    RommConfig,
    load_config,
    save_config,
)
from bifrost.errors import ApiError


def test_setup_success_writes_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local/",
            "--token",
            "rmm_token",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    assert config_file.exists()

    cfg = load_config(config_file)
    assert cfg.romm.url == "http://romm.local"


def test_setup_auth_error_does_not_write_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "unauthorized"})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_token",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_AUTH_ERROR
    assert not config_file.exists()


def test_setup_skip_verify_writes_config_without_http(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_token",
            "--skip-verify",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    assert config_file.exists()


def test_setup_invalid_token_returns_config_error(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "bad_token",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_CONFIG_ERROR
    assert not config_file.exists()


def test_setup_pair_success_writes_exchanged_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def fake_exchange(base_url: str, code: str) -> str:
        assert base_url == "http://romm.local"
        assert code == "MCM9FDSQ"
        return "rmm_from_pair"

    monkeypatch.setattr("bifrost.cli.exchange_pairing_code", fake_exchange)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--pair",
            "--pair-code",
            "MCM9-FDSQ",
            "--url",
            "http://romm.local",
            "--skip-verify",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.client_token == "rmm_from_pair"


def test_setup_pair_invalid_code_returns_config_error(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--pair",
            "--pair-code",
            "BAD",
            "--url",
            "http://romm.local",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_CONFIG_ERROR
    assert not config_file.exists()


def test_setup_pair_with_token_returns_config_error(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--pair",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_token",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_CONFIG_ERROR
    assert not config_file.exists()


def test_setup_pair_exchange_failure_returns_api_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def fake_exchange(base_url: str, code: str) -> str:
        raise ApiError("exchange failed")

    monkeypatch.setattr("bifrost.cli.exchange_pairing_code", fake_exchange)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--pair",
            "--pair-code",
            "MCM9-FDSQ",
            "--url",
            "http://romm.local",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_API_ERROR
    assert not config_file.exists()


def test_setup_pair_accepts_nested_exchange_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def fake_exchange(base_url: str, code: str) -> str:
        assert base_url == "http://romm.local"
        assert code == "R3DQZHHN"
        return "rmm_nested"

    monkeypatch.setattr("bifrost.cli.exchange_pairing_code", fake_exchange)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--pair",
            "--pair-code",
            "R3DQ-ZHHN",
            "--url",
            "http://romm.local",
            "--skip-verify",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.client_token == "rmm_nested"


def test_setup_preserves_existing_paths_when_not_configuring_paths(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    existing = AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_old"),
        nas=NasConfig(library_path="/data/library", resources_path="/data/resources"),
        esde=EsdeConfig(roms_path="~/Emulation/roms"),
        emudeck=EmudeckConfig(
            bios_path="~/Emulation/bios",
            media_path="~/Emulation/tools/downloaded_media",
        ),
    )
    save_config(existing, config_file)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_new",
            "--skip-verify",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.client_token == "rmm_new"
    assert cfg.nas.library_path == "/data/library"
    assert cfg.nas.resources_path == "/data/resources"
    assert cfg.esde.roms_path == "~/Emulation/roms"
    assert cfg.emudeck.media_path == "~/Emulation/tools/downloaded_media"


def test_setup_preserves_existing_sync_slot(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    existing = AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_old"),
    )
    existing.sync.slot = "main"
    save_config(existing, config_file)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_new",
            "--skip-verify",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.sync.slot == "main"


def test_setup_allows_explicit_path_overrides(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_token",
            "--skip-verify",
            "--nas-library-path",
            "/mnt/gaming/romm/library",
            "--nas-resources-path",
            "/mnt/gaming/romm/resources",
            "--esde-roms-path",
            "~/Emulation/roms",
            "--emudeck-bios-path",
            "~/Emulation/bios",
            "--emudeck-media-path",
            "~/Emulation/tools/downloaded_media",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.nas.library_path == "/mnt/gaming/romm/library"
    assert cfg.nas.resources_path == "/mnt/gaming/romm/resources"
    assert cfg.esde.roms_path == "~/Emulation/roms"
    assert cfg.emudeck.bios_path == "~/Emulation/bios"
    assert cfg.emudeck.media_path == "~/Emulation/tools/downloaded_media"


def test_setup_wizard_reuses_existing_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"
    existing = AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_old", device_id="device-1"),
        nas=NasConfig(library_path="/data/library", resources_path="/data/resources"),
        esde=EsdeConfig(roms_path="~/Emulation/roms"),
        emudeck=EmudeckConfig(
            bios_path="~/Emulation/bios",
            media_path="~/Emulation/tools/downloaded_media",
        ),
    )
    save_config(existing, config_file)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    # Wizard confirm order for an existing config with a device_id already set
    # (device authorization is asked first and answered "no"):
    # use pairing? -> keep existing token? -> update paths? -> configure save sync?
    # (the enroll-device confirm is skipped since device_id is already populated).
    confirm_answers = iter([False, False, True, False, True])

    def fake_confirm(*_: Any, **__: Any) -> bool:
        return next(confirm_answers)

    def fake_prompt(_message: str, default: str | None = None, **_: Any) -> str:
        return default or ""

    monkeypatch.setattr("bifrost.cli.confirm", fake_confirm)
    monkeypatch.setattr("bifrost.cli.ask", fake_prompt)

    runner = CliRunner()
    result = runner.invoke(main, ["setup", "--config", str(config_file)])

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.url == "http://romm.local"
    assert cfg.romm.client_token == "rmm_old"
    assert cfg.romm.device_id == "device-1"
    assert cfg.nas.library_path == "/data/library"
    assert cfg.emudeck.media_path == "~/Emulation/tools/downloaded_media"
    # Accepting the default at the save-sync prompt should reuse the existing setting.
    assert cfg.sync.save_sync_enabled is True


def test_setup_wizard_can_change_selected_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"
    existing = AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_old"),
        nas=NasConfig(library_path="/data/library", resources_path="/data/resources"),
        esde=EsdeConfig(roms_path="~/Emulation/roms"),
        emudeck=EmudeckConfig(
            bios_path="~/Emulation/bios",
            media_path="~/Emulation/tools/downloaded_media",
        ),
    )
    save_config(existing, config_file)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    # Wizard confirm order here: device authorization? -> use pairing? -> keep existing token? -> update
    # paths? -> configure save sync? -> enroll device now? (this config has no
    # device_id yet, so the enroll-device confirm fires too; answer it "no" since
    # the mocked transport doesn't stub POST /api/devices).
    confirm_answers = iter([False, False, True, True, False, False])

    def fake_confirm(*_: Any, **__: Any) -> bool:
        return next(confirm_answers)

    def fake_prompt(message: str, default: str | None = None, **_: Any) -> str:
        if message == "NAS library path":
            return "/new/library"
        return default or ""

    monkeypatch.setattr("bifrost.cli.confirm", fake_confirm)
    monkeypatch.setattr("bifrost.cli.ask", fake_prompt)

    runner = CliRunner()
    result = runner.invoke(main, ["setup", "--config", str(config_file)])

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.nas.library_path == "/new/library"
    assert cfg.nas.resources_path == "/data/resources"
    assert cfg.romm.client_token == "rmm_old"
    # save-sync prompt was declined, changing it from the config default of True.
    assert cfg.sync.save_sync_enabled is False
    # enroll-device prompt was declined, so no device_id gets set.
    assert cfg.romm.device_id == ""


def test_setup_wizard_enrolls_device_when_confirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/api/devices" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "device_id": "device-new",
                    "name": "Bifrost on test-host",
                    "created_at": "2026-06-19T10:00:00Z",
                },
            )
        return httpx.Response(404, json={})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    confirm_answers = iter([False, False, False, False, True])

    def fake_confirm(*_: Any, **__: Any) -> bool:
        return next(confirm_answers)

    def fake_prompt(message: str, default: str | None = None, **_: Any) -> str:
        if message == "RomM URL":
            return "http://romm.local"
        if message == "RomM Client Token":
            return "rmm_test_token"
        return default or ""

    monkeypatch.setattr("bifrost.cli.confirm", fake_confirm)
    monkeypatch.setattr("bifrost.cli.ask", fake_prompt)

    runner = CliRunner()
    result = runner.invoke(main, ["setup", "--config", str(config_file)])

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.device_id == "device-new"
    assert "Device enrollment saved to config" in result.output


def test_setup_flag_mode_enrolls_device_with_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/api/devices" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "device_id": "device-flag",
                    "name": "Bifrost on test-host",
                    "created_at": "2026-06-19T10:00:00Z",
                },
            )
        return httpx.Response(404, json={})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    def fake_prompt(_message: str, default: str | None = None, **_: Any) -> str:
        return default or ""

    monkeypatch.setattr("bifrost.cli.ask", fake_prompt)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_token",
            "--config",
            str(config_file),
            "--enroll-device",
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.device_id == "device-flag"
    assert "Device enrollment saved to config" in result.output


def test_setup_flag_mode_skips_enroll_without_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={})

    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_token",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK
    cfg = load_config(config_file)
    assert cfg.romm.device_id == ""


def test_setup_device_auth_stores_token_and_device_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bifrost.device_auth import DeviceAuthRequest, DeviceAuthResult

    config_file = tmp_path / "config.toml"
    request = DeviceAuthRequest(
        device_code="dc",
        user_code="ABCD-1234",
        verification_url="http://romm.local/pair/device",
        verification_url_complete="http://romm.local/pair/device?user_code=ABCD-1234",
        expires_in=600,
        interval=5,
    )
    monkeypatch.setattr("bifrost.cli.start_device_authorization", lambda *a, **k: request)
    monkeypatch.setattr(
        "bifrost.cli.wait_for_approval",
        lambda *a, **k: DeviceAuthResult("rmm_from_device", "dev-9", ["roms.read"], None),
    )
    monkeypatch.setattr("bifrost.cli.render_qr", lambda url: None)

    result = CliRunner().invoke(
        main,
        [
            "setup",
            "--device-auth",
            "--url",
            "http://romm.local",
            "--skip-verify",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK, result.output
    assert "ABCD-1234" in result.output
    cfg = load_config(config_file)
    assert cfg.romm.client_token == "rmm_from_device"
    assert cfg.romm.device_id == "dev-9"


def test_setup_device_auth_with_token_returns_config_error(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        main,
        [
            "setup",
            "--device-auth",
            "--token",
            "rmm_token",
            "--url",
            "http://romm.local",
            "--config",
            str(tmp_path / "config.toml"),
        ],
    )
    assert result.exit_code == EXIT_CONFIG_ERROR


def _patch_httpx(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    original_init = httpx.Client.__init__

    def patched_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched_init)


def test_setup_stores_the_login_in_a_profile_named_after_the_romm_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bifrost.profile_store import active_profile, default_profile, load_profile

    config_file = tmp_path / "config.toml"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"username": "Anna"})
        return httpx.Response(404, json={})

    _patch_httpx(monkeypatch, handler)

    result = CliRunner().invoke(
        main,
        [
            "setup",
            "--url",
            "http://romm.local",
            "--token",
            "rmm_anna",
            "--config",
            str(config_file),
        ],
    )

    assert result.exit_code == EXIT_OK, result.output
    assert "profile 'anna'" in result.output
    assert load_profile(config_file, "anna").client_token == "rmm_anna"
    assert active_profile(config_file) == default_profile(config_file) == "anna"
    assert 'client_token = ""' in config_file.read_text(encoding="utf-8")
    assert load_config(config_file).romm.client_token == "rmm_anna"


def test_setup_keeps_the_login_in_config_when_the_username_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_file = tmp_path / "config.toml"
    _patch_httpx(
        monkeypatch,
        lambda r: (
            httpx.Response(200, json={"status": "ok"})
            if r.url.path == "/api/heartbeat"
            else httpx.Response(403, json={})
        ),
    )

    result = CliRunner().invoke(
        main,
        ["setup", "--url", "http://romm.local", "--token", "rmm_x1", "--config", str(config_file)],
    )

    assert result.exit_code == EXIT_OK, result.output
    assert 'client_token = "rmm_x1"' in config_file.read_text(encoding="utf-8")
    assert not (tmp_path / "profiles").exists()

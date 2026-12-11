from __future__ import annotations

import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from bifrost.cli import EXIT_CONFIG_ERROR, EXIT_OK, main
from bifrost.config import AppConfig, RommConfig, load_config, save_config
from bifrost.errors import ConfigError, ConfigPermissionError
from bifrost.profile_store import (
    DEFAULT_PROFILE,
    ProfileCredentials,
    active_profile,
    list_profiles,
    load_profile,
    remove_profile,
    save_profile,
    set_active_profile,
)


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    save_config(
        AppConfig(
            romm=RommConfig(url="http://romm.local", client_token="rmm_default", device_id="dev-d")
        ),
        path,
    )
    return path


def test_without_profiles_the_config_file_is_the_default(config_path: Path) -> None:
    config = load_config(config_path)
    assert config.profile == DEFAULT_PROFILE
    assert (config.romm.client_token, config.romm.device_id) == ("rmm_default", "dev-d")
    assert active_profile(config_path) == DEFAULT_PROFILE
    assert list_profiles(config_path) == []


def test_active_profile_overlays_credentials_only(config_path: Path) -> None:
    save_profile(config_path, "anna", ProfileCredentials("rmm_anna", "dev-a"))
    set_active_profile(config_path, "anna")

    config = load_config(config_path)

    assert config.profile == "anna"
    assert (config.romm.client_token, config.romm.device_id) == ("rmm_anna", "dev-a")
    assert config.romm.url == "http://romm.local"  # shared settings stay shared


def test_save_config_never_writes_a_profile_into_config_toml(config_path: Path) -> None:
    save_profile(config_path, "anna", ProfileCredentials("rmm_anna", "dev-a"))
    set_active_profile(config_path, "anna")

    config = load_config(config_path)
    save_config(config.model_copy(update={"output": config.output}), config_path)

    set_active_profile(config_path, DEFAULT_PROFILE)
    restored = load_config(config_path)
    assert (restored.romm.client_token, restored.romm.device_id) == ("rmm_default", "dev-d")


def test_profile_files_are_private(config_path: Path) -> None:
    path = save_profile(config_path, "anna", ProfileCredentials("rmm_anna"))
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    path.chmod(0o644)
    with pytest.raises(ConfigPermissionError):
        load_profile(config_path, "anna")


@pytest.mark.parametrize("name", ["", "Anna", "a b", "../x", "-x", "x" * 33])
def test_invalid_names_are_rejected(config_path: Path, name: str) -> None:
    with pytest.raises(ConfigError):
        save_profile(config_path, name, ProfileCredentials("rmm_x"))


def test_default_cannot_be_stored_or_removed(config_path: Path) -> None:
    with pytest.raises(ConfigError):
        save_profile(config_path, DEFAULT_PROFILE, ProfileCredentials("rmm_x"))
    with pytest.raises(ConfigError):
        remove_profile(config_path, DEFAULT_PROFILE)


def test_removed_active_profile_falls_back_to_default(config_path: Path) -> None:
    save_profile(config_path, "anna", ProfileCredentials("rmm_anna"))
    set_active_profile(config_path, "anna")
    with pytest.raises(ConfigError):
        remove_profile(config_path, "anna")  # still active

    set_active_profile(config_path, DEFAULT_PROFILE)
    remove_profile(config_path, "anna")
    assert list_profiles(config_path) == []


def test_unknown_profile_cannot_be_activated(config_path: Path) -> None:
    with pytest.raises(ConfigError):
        set_active_profile(config_path, "ghost")
    assert not os.path.exists(config_path.parent / "profiles" / "active")


def test_cli_add_use_list_remove(config_path: Path) -> None:
    runner = CliRunner()
    base = ["--config", str(config_path)]

    added = runner.invoke(main, ["profile", "add", "luca", "--token", "rmm_luca", *base])
    assert added.exit_code == EXIT_OK, added.output
    assert "luca" in runner.invoke(main, ["profile", "list", *base]).output

    again = runner.invoke(main, ["profile", "add", "luca", "--token", "rmm_x", *base])
    assert again.exit_code == EXIT_CONFIG_ERROR

    assert runner.invoke(main, ["profile", "use", "luca", *base]).exit_code == EXIT_OK
    assert load_config(config_path).romm.client_token == "rmm_luca"

    blocked = runner.invoke(main, ["profile", "remove", "luca", "--yes", *base])
    assert blocked.exit_code == EXIT_CONFIG_ERROR

    runner.invoke(main, ["profile", "use", DEFAULT_PROFILE, *base])
    assert runner.invoke(main, ["profile", "remove", "luca", "--yes", *base]).exit_code == EXIT_OK
    assert list_profiles(config_path) == []

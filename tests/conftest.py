"""Shared pytest fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect XDG_CACHE_HOME to a per-test tmpdir.

    Prevents cross-test pollution when the disk cache is enabled by default —
    otherwise a cache hit from one test can shadow the mocked HTTP responses
    of another test.
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))


@pytest.fixture(autouse=True)
def _no_avatar_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI fetches profile pictures best-effort; tests must not reach for a network."""
    monkeypatch.setattr("bifrost.cli.refresh_avatar", lambda *args, **kwargs: False)


@pytest.fixture(autouse=True)
def _no_token_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removing a user revokes their RomM login; tests must not reach for a network."""
    monkeypatch.setattr("bifrost.users.revoke_or_owe", lambda *args, **kwargs: True)
    monkeypatch.setattr("bifrost.cli.pay_owed", lambda *args, **kwargs: (0, 0))

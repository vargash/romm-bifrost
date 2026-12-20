from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from pytest_httpx import HTTPXMock

from bifrost import update
from bifrost.cli import EXIT_API_ERROR, EXIT_OK, main

WHEEL = "romm_bifrost-9.0.0-py3-none-any.whl"
OLD_WHEEL = f"romm_bifrost-{update.__version__}-py3-none-any.whl"
BODY = b"wheel-bytes"
BASE = "https://example.test"


def _release(tag: str, wheel: str, sums: bool = True) -> dict[str, object]:
    assets = [{"name": wheel, "browser_download_url": f"{BASE}/{wheel}"}]
    if sums:
        assets.append({"name": "SHA256SUMS", "browser_download_url": f"{BASE}/{tag}/SHA256SUMS"})
    return {"tag_name": tag, "body": "notes", "assets": assets}


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(update, "STATE_FILE", tmp_path / "state" / "update.json")
    monkeypatch.setattr(update, "WHEELS_DIR", tmp_path / "wheels")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(update, "_pipx", lambda: ["pipx"])
    monkeypatch.setattr(update, "_bifrost_bin", lambda: "bifrost")
    monkeypatch.setattr(update, "is_pipx_install", lambda: True)
    monkeypatch.setattr(update, "_extras", lambda: "watch")
    return tmp_path


def test_version_ordering() -> None:
    assert update.parse_version("v0.10.1") > update.parse_version("0.9.9")
    assert update.is_newer("9.0.0")
    assert not update.is_newer(update.__version__)


def test_check_records_state_and_pending(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=f"{update._API}/latest", json=_release("v9.0.0", WHEEL))
    assert update.pending_update() is None
    release = update.check_for_update()
    assert release is not None and release.version == "9.0.0"
    assert update.pending_update() == "9.0.0"


def test_check_offline_raises_and_keeps_state(httpx_mock: HTTPXMock) -> None:
    import httpx

    httpx_mock.add_exception(httpx.ConnectError("down"))
    with pytest.raises(update.UpdateError):
        update.check_for_update()


class _Pipx:
    """Records subprocess calls; ``fail`` makes calls whose argv contains it exit 1."""

    def __init__(self, fail: str | None = None, version: str = "9.0.0") -> None:
        self.calls: list[list[str]] = []
        self.fail = fail
        self.version = version

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[1:2] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, f"bifrost, version {self.version}", "")
        bad = self.fail is not None and any(self.fail in part for part in argv)
        return subprocess.CompletedProcess(argv, 1 if bad else 0, "", "boom" if bad else "")


def _serve(httpx_mock: HTTPXMock, digest: str | None = None) -> None:
    digest = digest or hashlib.sha256(BODY).hexdigest()
    httpx_mock.add_response(url=f"{update._API}/latest", json=_release("v9.0.0", WHEEL))
    httpx_mock.add_response(url=f"{BASE}/{WHEEL}", content=BODY)
    httpx_mock.add_response(url=f"{BASE}/v9.0.0/SHA256SUMS", text=f"{digest}  {WHEEL}\n")


def _cached_previous(sandbox: Path) -> Path:
    previous = sandbox / "wheels" / OLD_WHEEL
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"old")
    return previous


def test_apply_installs_then_finishes_with_new_binary(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, sandbox: Path
) -> None:
    _serve(httpx_mock)
    previous = _cached_previous(sandbox)
    units = sandbox / "config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / "bifrost-sync.timer").write_text("")
    run = _Pipx()
    monkeypatch.setattr(update, "_run", run)
    assert update.apply_update(lambda _line: None) == "9.0.0"
    flat = [" ".join(c) for c in run.calls]
    assert "pipx install --force" in flat[0] and WHEEL in flat[0] and "romm-bifrost[watch]" in flat[0]
    assert any(c.startswith("bifrost config migrate") for c in flat)
    assert "bifrost systemd install --no-save-sync" in flat
    assert not previous.exists()  # superseded: the new wheel is the next rollback copy
    assert (sandbox / "wheels" / WHEEL).exists()


def test_bad_checksum_aborts_before_touching_install(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, sandbox: Path
) -> None:
    _serve(httpx_mock, digest="0" * 64)
    _cached_previous(sandbox)
    run = _Pipx()
    monkeypatch.setattr(update, "_run", run)
    with pytest.raises(update.UpdateError, match="Checksum"):
        update.apply_update(lambda _line: None)
    assert run.calls == []
    assert not (sandbox / "wheels" / WHEEL).exists()


def test_failed_migration_rolls_back_to_previous_wheel(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, sandbox: Path
) -> None:
    _serve(httpx_mock)
    previous = _cached_previous(sandbox)
    run = _Pipx(fail="migrate")
    monkeypatch.setattr(update, "_run", run)
    with pytest.raises(update.UpdateError, match="rolled back"):
        update.apply_update(lambda _line: None)
    installs = [c for c in run.calls if c[:3] == ["pipx", "install", "--force"]]
    assert len(installs) == 2 and previous.name in installs[1][-1]
    assert previous.exists() and not (sandbox / "wheels" / WHEEL).exists()


def test_wrong_reported_version_rolls_back(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, sandbox: Path
) -> None:
    _serve(httpx_mock)
    _cached_previous(sandbox)
    run = _Pipx(version="0.0.1")
    monkeypatch.setattr(update, "_run", run)
    with pytest.raises(update.UpdateError, match="rolled back"):
        update.apply_update(lambda _line: None)


def test_rollback_wheel_downloaded_when_not_cached(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(httpx_mock)
    httpx_mock.add_response(
        url=f"{update._API}/tags/v{update.__version__}", json=_release(f"v{update.__version__}", OLD_WHEEL, sums=False)
    )
    httpx_mock.add_response(url=f"{BASE}/{OLD_WHEEL}", content=b"old")
    monkeypatch.setattr(update, "_run", _Pipx())
    assert update.apply_update(lambda _line: None) == "9.0.0"


def test_refuses_without_pipx_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "is_pipx_install", lambda: False)
    with pytest.raises(update.UpdateError, match="pipx"):
        update.apply_update(lambda _line: None)


def test_cli_check_reports_available(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=f"{update._API}/latest", json=_release("v9.0.0", WHEEL))
    result = CliRunner().invoke(main, ["update"])
    assert result.exit_code == EXIT_OK
    assert "Update available" in result.output and "--apply" in result.output


def test_cli_check_offline_exits_api_error(httpx_mock: HTTPXMock) -> None:
    import httpx

    httpx_mock.add_exception(httpx.ConnectError("down"))
    assert CliRunner().invoke(main, ["update"]).exit_code == EXIT_API_ERROR


_REAL_EXTRAS = update._extras


def test_extras_always_include_the_qr_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        update.importlib.util, "find_spec", lambda name: object() if name == "pygame" else None
    )
    assert _REAL_EXTRAS() == "gui,qr"

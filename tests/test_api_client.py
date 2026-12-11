from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from bifrost.api.client import RetryConfig, RommApiClient
from bifrost.config import AppConfig, CacheConfig, RommConfig
from bifrost.errors import ApiError, AuthenticationError


def make_config() -> AppConfig:
    return AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_token"),
        cache=CacheConfig(enabled=False),
    )


def test_heartbeat_success_with_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer rmm_token"
        if request.url.path == "/api/heartbeat":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    hb = client.heartbeat()
    assert hb.status == "ok"
    client.close()


def test_heartbeat_romm_5_1_0_nested_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/heartbeat":
            return httpx.Response(
                200,
                json={
                    "SYSTEM": {"VERSION": "5.1.0", "SHOW_SETUP_WIZARD": False},
                    "METADATA_SOURCES": {},
                    "FILESYSTEM": {},
                    "EMULATION": {},
                    "FRONTEND": {},
                    "OIDC": {},
                    "TASKS": {},
                },
            )
        return httpx.Response(404, json={})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    hb = client.heartbeat()
    assert hb.version == "5.1.0"
    assert hb.summary == "ok (RomM 5.1.0)"
    client.close()


def test_untrack_save() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.url.path == "/api/saves/55/untrack"
        return httpx.Response(200, json={"id": 55, "device_syncs": []})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    data = client.untrack_save(55, "device-1")
    assert data["id"] == 55
    assert calls == [("POST", "/api/saves/55/untrack")]
    client.close()


def test_authentication_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "unauthorized"})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    with pytest.raises(AuthenticationError):
        client.heartbeat()
    client.close()


def test_retry_then_success() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, json={"detail": "try later"})
        return httpx.Response(200, json={"status": "ok"})

    client = RommApiClient(
        make_config(),
        retry=RetryConfig(attempts=2, backoff_seconds=0),
        transport=httpx.MockTransport(handler),
    )
    hb = client.heartbeat()
    assert hb.status == "ok"
    assert calls["count"] == 2
    client.close()


def test_invalid_json_raises_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    with pytest.raises(ApiError):
        client.heartbeat()
    client.close()


def test_list_roms_accepts_paged_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/roms":
            return httpx.Response(200, json={"data": [{"id": 1, "fs_name": "game.chd"}]})
        return httpx.Response(404, json={})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    roms = client.list_roms()
    assert len(roms) == 1
    assert roms[0].fs_name == "game.chd"
    client.close()


def test_list_roms_does_not_send_removed_filter_values_param() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/roms":
            seen.append(dict(request.url.params))
            return httpx.Response(200, json={"items": [], "total": 0})
        return httpx.Response(404, json={})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    client.list_roms_raw(use_cache=False)
    client.close()

    assert seen
    assert all("with_filter_values" not in params for params in seen)


@pytest.mark.parametrize("state_id", [None, 7])
def test_upload_state_file_sends_device_id(tmp_path: Path, state_id: int | None) -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"id": 7})

    state = tmp_path / "Mario.state1"
    state.write_bytes(b"state")
    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    client.upload_state_file(1, state, state_id=state_id, device_id="device-1")
    client.close()

    assert seen[0]["device_id"] == "device-1"


@pytest.mark.parametrize(
    ("status", "body", "missing"),
    [
        (404, '{"detail":"Not Found"}', True),
        (405, '{"detail":"Method Not Allowed"}', True),
        (404, '{"detail":"Token is bound to another device"}', False),
        (403, '{"detail":"Forbidden"}', False),
    ],
)
def test_api_error_endpoint_missing(status: int, body: str, missing: bool) -> None:
    exc = ApiError(f"RomM API request failed: {status} {body}", http_status=status)
    assert exc.endpoint_missing is missing


def test_get_rom_uses_lightweight_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/roms/7/simple"
        return httpx.Response(200, json={"id": 7, "files": [{"file_name": "Disc 1.chd"}]})

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    assert client.get_rom(7)["files"][0]["file_name"] == "Disc 1.chd"
    client.close()


def _session(session_id: int, initiated_at: str) -> dict:
    return {
        "id": session_id,
        "device_id": "dev-1",
        "user_id": 1,
        "status": "completed",
        "initiated_at": initiated_at,
        "operations_planned": 2,
        "operations_completed": 2,
        "operations_failed": 0,
        "created_at": initiated_at,
        "updated_at": initiated_at,
    }


def test_last_sync_session_picks_newest_regardless_of_order() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/sync/sessions"
        assert request.url.params["device_id"] == "dev-1"
        return httpx.Response(
            200,
            json=[_session(1, "2026-12-01T10:00:00"), _session(2, "2026-12-09T10:00:00")],
        )

    client = RommApiClient(make_config(), transport=httpx.MockTransport(handler))
    last = client.last_sync_session("dev-1")
    assert last is not None and last.id == 2
    client.close()


def test_last_sync_session_none_when_empty() -> None:
    client = RommApiClient(
        make_config(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))
    )
    assert client.last_sync_session("dev-1") is None
    client.close()


def _roms_client(tmp_path: Path, handler) -> RommApiClient:
    from bifrost.config import CacheConfig

    config = AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_token"),
        cache=CacheConfig(cache_dir=str(tmp_path), ttl_roms_hours=0),  # always expired
    )
    return RommApiClient(config, transport=httpx.MockTransport(handler))


def test_incremental_rom_refresh_drops_roms_deleted_on_the_server(tmp_path: Path) -> None:
    from bifrost.cache import BifrostCache
    from bifrost.config import CacheConfig

    seed = BifrostCache(CacheConfig(cache_dir=str(tmp_path)))
    seed.set(
        "roms",
        [{"id": 1, "name": "A"}, {"id": 2, "name": "Deleted"}, {"id": 3, "name": "C"}],
        full_fetch=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/roms/identifiers":
            return httpx.Response(200, json=[1, 3, 4])
        if request.url.path == "/api/roms":
            return httpx.Response(200, json={"items": [{"id": 4, "name": "New"}]})
        return httpx.Response(404, json={})

    client = _roms_client(tmp_path, handler)
    assert sorted(r["id"] for r in client.list_roms_raw()) == [1, 3, 4]
    client.close()


def test_incremental_rom_refresh_keeps_the_cache_when_identifiers_fail(tmp_path: Path) -> None:
    from bifrost.cache import BifrostCache
    from bifrost.config import CacheConfig

    BifrostCache(CacheConfig(cache_dir=str(tmp_path))).set(
        "roms", [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}], full_fetch=True
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/roms/identifiers":
            return httpx.Response(500, json={})
        return httpx.Response(200, json={"items": []})

    client = RommApiClient(
        AppConfig(
            romm=RommConfig(url="http://romm.local", client_token="rmm_token"),
            cache=CacheConfig(cache_dir=str(tmp_path), ttl_roms_hours=0),
        ),
        retry=RetryConfig(attempts=1),
        transport=httpx.MockTransport(handler),
    )
    assert sorted(r["id"] for r in client.list_roms_raw()) == [1, 2]
    client.close()

from __future__ import annotations

import httpx
import pytest

from bifrost.device_auth import (
    DEFAULT_SCOPES,
    DeviceAuthRequest,
    start_device_authorization,
    wait_for_approval,
)
from bifrost.errors import ApiError

REQUEST = DeviceAuthRequest(
    device_code="dc",
    user_code="ABCD-1234",
    verification_url="http://romm.local/pair/device",
    verification_url_complete="http://romm.local/pair/device?user_code=ABCD-1234",
    expires_in=60,
    interval=2,
)


def test_start_builds_urls_and_sends_scopes() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen.update(json.loads(request.content))
        assert "Authorization" not in request.headers
        return httpx.Response(
            201,
            json={
                "device_code": "dc",
                "user_code": "ABCD-1234",
                "verification_path": "/pair/device",
                "verification_path_complete": "/pair/device?user_code=ABCD-1234",
                "expires_in": 600,
                "interval": 5,
            },
        )

    req = start_device_authorization(
        "http://romm.local/",
        identifier="aa:bb",
        name="Bifrost on box",
        client_name="bifrost",
        platform="linux",
        client_version="1",
        transport=httpx.MockTransport(handler),
    )
    assert req.verification_url_complete == "http://romm.local/pair/device?user_code=ABCD-1234"
    assert req.interval == 5
    assert seen["requested_scopes"] == list(DEFAULT_SCOPES)
    assert seen["client_device_identifier"] == "aa:bb"


def _poller(responses: list[httpx.Response]):
    calls = iter(responses)
    return httpx.MockTransport(lambda request: next(calls))


def test_wait_polls_until_approved() -> None:
    sleeps: list[float] = []
    transport = _poller(
        [
            httpx.Response(400, json={"detail": "authorization_pending"}),
            httpx.Response(400, json={"detail": "slow_down"}),
            httpx.Response(
                200,
                json={
                    "id": 1,
                    "access_token": "rmm_abc",
                    "device_id": "dev-1",
                    "scopes": ["roms.read"],
                    "expires_at": None,
                },
            ),
        ]
    )
    result = wait_for_approval(
        "http://romm.local", REQUEST, transport=transport, sleep=sleeps.append, monotonic=lambda: 0
    )
    assert (result.access_token, result.device_id) == ("rmm_abc", "dev-1")
    assert result.token_id == 1
    assert sleeps == [2, 7]  # slow_down adds 5 seconds


@pytest.mark.parametrize("detail", ["access_denied", "expired_token"])
def test_wait_stops_on_terminal_errors(detail: str) -> None:
    transport = _poller([httpx.Response(400, json={"detail": detail})])
    with pytest.raises(ApiError):
        wait_for_approval(
            "http://romm.local",
            REQUEST,
            transport=transport,
            sleep=lambda _: None,
            monotonic=lambda: 0,
        )


def test_wait_gives_up_at_deadline() -> None:
    clock = iter([0, 59, 59])
    transport = _poller([httpx.Response(400, json={"detail": "authorization_pending"})] * 3)
    with pytest.raises(ApiError, match="expired"):
        wait_for_approval(
            "http://romm.local",
            REQUEST,
            transport=transport,
            sleep=lambda _: None,
            monotonic=lambda: next(clock),
        )


def test_render_qr_draws_the_link() -> None:
    pytest.importorskip("segno")
    from bifrost.device_auth import render_qr

    art = render_qr("http://romm.local/pair/device?user_code=ABCD-1234")
    assert art and "█" in art and len(art.splitlines()) > 15

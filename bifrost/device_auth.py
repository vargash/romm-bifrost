"""RomM device authorization flow: approve this device from a browser instead of typing a code.

The device asks RomM for a short user code, shows a link (and a QR code when the
optional ``segno`` package is installed), then polls until someone approves it
in the RomM web UI. RomM answers with a scoped token and the id of the device it
created, so no separate enrollment is needed.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from bifrost.errors import ApiError, NetworkError

# Everything Bifrost reads or writes on RomM: library, assets (saves, states),
# devices and sync, per-user ROM data, the heartbeat and the user's own profile.
DEFAULT_SCOPES: tuple[str, ...] = (
    "me.read",
    "roms.read",
    "platforms.read",
    "firmware.read",
    "assets.read",
    "assets.write",
    "devices.read",
    "devices.write",
    "roms.user.read",
    "roms.user.write",
    "collections.read",
)

_TERMINAL_ERRORS = {
    "access_denied": "The request was denied in RomM.",
    "expired_token": "The authorization request expired. Run setup again.",
}


@dataclass(frozen=True)
class DeviceAuthRequest:
    device_code: str
    user_code: str
    verification_url: str
    verification_url_complete: str
    expires_in: int
    interval: int


@dataclass(frozen=True)
class DeviceAuthResult:
    access_token: str
    device_id: str
    scopes: list[str]
    expires_at: str | None
    token_id: int | None = None  # RomM's id of the token, needed to revoke it later


def _post(
    client: httpx.Client, path: str, payload: dict[str, object], base_url: str
) -> httpx.Response:
    try:
        return client.post(path, json=payload)
    except httpx.RequestError as exc:
        raise NetworkError(f"Unable to reach RomM API at {base_url}") from exc


def start_device_authorization(
    base_url: str,
    *,
    identifier: str,
    name: str,
    client_name: str,
    platform: str | None,
    client_version: str | None,
    scopes: tuple[str, ...] = DEFAULT_SCOPES,
    timeout_seconds: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> DeviceAuthRequest:
    """POST /api/auth/device/init: ask RomM for a device code and a user code."""
    base = base_url.rstrip("/")
    payload: dict[str, object] = {
        "client_device_identifier": identifier,
        "name": name,
        "client": client_name,
        "requested_scopes": list(scopes),
    }
    if platform:
        payload["platform"] = platform
    if client_version:
        payload["client_version"] = client_version
    with httpx.Client(base_url=base, timeout=timeout_seconds, transport=transport) as client:
        response = _post(client, "/api/auth/device/init", payload, base)
    if response.is_error:
        raise ApiError(
            f"Device authorization failed: {response.status_code} {response.text.strip()}",
            http_status=response.status_code,
        )
    try:
        data = response.json()
        return DeviceAuthRequest(
            device_code=data["device_code"],
            user_code=data["user_code"],
            verification_url=base + data["verification_path"],
            verification_url_complete=base + data["verification_path_complete"],
            expires_in=int(data["expires_in"]),
            interval=max(1, int(data["interval"])),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise ApiError("Unexpected response from /api/auth/device/init") from exc


def wait_for_approval(
    base_url: str,
    request: DeviceAuthRequest,
    *,
    timeout_seconds: float = 10.0,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> DeviceAuthResult:
    """Poll POST /api/auth/device/token until the user approves, denies or the code expires."""
    base = base_url.rstrip("/")
    deadline = monotonic() + request.expires_in
    interval = request.interval
    with httpx.Client(base_url=base, timeout=timeout_seconds, transport=transport) as client:
        while True:
            response = _post(
                client, "/api/auth/device/token", {"device_code": request.device_code}, base
            )
            if response.status_code == 200:
                try:
                    data = response.json()
                    return DeviceAuthResult(
                        access_token=data["access_token"],
                        device_id=data["device_id"],
                        scopes=list(data.get("scopes") or []),
                        expires_at=data.get("expires_at"),
                        token_id=data["id"] if isinstance(data.get("id"), int) else None,
                    )
                except (ValueError, KeyError, TypeError) as exc:
                    raise ApiError("Unexpected response from /api/auth/device/token") from exc

            detail = _error_detail(response)
            if response.status_code == 400 and detail in _TERMINAL_ERRORS:
                raise ApiError(_TERMINAL_ERRORS[detail], http_status=400)
            if response.status_code == 400 and detail == "slow_down":
                interval += 5
            elif response.status_code == 429:
                interval += 5
            elif not (response.status_code == 400 and detail == "authorization_pending"):
                raise ApiError(
                    f"Device authorization failed: {response.status_code} {response.text.strip()}",
                    http_status=response.status_code,
                )

            if monotonic() + interval >= deadline:
                raise ApiError(_TERMINAL_ERRORS["expired_token"])
            sleep(interval)


def _error_detail(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) else None


def render_qr(url: str) -> str | None:
    """Return a terminal QR code for ``url``, or None when ``segno`` is not installed."""
    try:
        import segno
    except ImportError:
        return None
    import io

    buffer = io.StringIO()
    segno.make(url, error="m").terminal(out=buffer, compact=True)
    return buffer.getvalue()


def _mac_address() -> str | None:
    """The primary NIC's MAC address, or None when only a random value is available."""
    import uuid

    node = uuid.getnode()
    if node >> 40 & 1:  # multicast bit set: a random fallback, not a real MAC
        return None
    return ":".join(f"{(node >> (8 * i)) & 0xFF:02x}" for i in range(5, -1, -1))


def begin_authorization(base_url: str) -> DeviceAuthRequest:
    """Ask RomM for a code to approve, identifying this machine and this Bifrost."""
    import platform

    from bifrost import __version__

    hostname = platform.node() or "bifrost"
    return start_device_authorization(
        base_url,
        identifier=_mac_address() or hostname,
        name=f"Bifrost on {hostname}",
        client_name="bifrost",
        platform=platform.system().lower(),
        client_version=__version__,
    )


def qr_matrix(url: str) -> list[list[bool]] | None:
    """The QR code of ``url`` as rows of dark/light modules, or None without ``segno``."""
    try:
        import segno
    except ImportError:
        return None
    return [[bool(cell) for cell in row] for row in segno.make(url, error="m").matrix]

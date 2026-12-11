from __future__ import annotations

import httpx

from bifrost.activity import announce_playing, clear_playing
from bifrost.api.client import RommApiClient
from bifrost.api.models import PlatformSummary, RomSummary
from bifrost.config import AppConfig, CacheConfig, RommConfig


class RecordingClient:
    def list_platforms(self) -> list[PlatformSummary]:
        return [
            PlatformSummary(id=67, fs_slug="mastersystem"),
            PlatformSummary(id=134, fs_slug="gamegear"),
        ]

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple] = []

    def send_activity_heartbeat(self, rom_id: int, device_id: str) -> None:
        self.calls.append(("heartbeat", rom_id, device_id))
        if self.fail:
            raise RuntimeError("boom")

    def clear_activity(self, device_id: str) -> None:
        self.calls.append(("clear", device_id))
        if self.fail:
            raise RuntimeError("boom")


ROMS = [
    RomSummary(id=1, fs_name="Mario.nes", name="Mario"),
    RomSummary(id=2, fs_name="Zelda.nes", name="Zelda"),
]


def test_announce_sends_heartbeat_for_matching_rom() -> None:
    client = RecordingClient()
    announce_playing(client, "dev-1", ["Zelda"], ROMS)
    assert client.calls == [("heartbeat", 2, "dev-1")]


def test_announce_uses_platform_folder_when_same_file_is_on_two_platforms() -> None:
    roms = [
        RomSummary(id=10, fs_name="Asterix.zip", name="Asterix", platform_id=67),
        RomSummary(id=20, fs_name="Asterix.zip", name="Asterix", platform_id=134),
    ]
    client = RecordingClient()
    announce_playing(client, "dev-1", ["Asterix"], roms)
    assert client.calls == []  # ambiguous without the path

    announce_playing(client, "dev-1", ["Asterix"], roms, "/home/u/roms/gamegear/Asterix.zip")
    assert client.calls == [("heartbeat", 20, "dev-1")]


def test_announce_skips_without_device_or_match() -> None:
    client = RecordingClient()
    announce_playing(client, "", ["Zelda"], ROMS)
    announce_playing(client, "dev-1", ["Unknown"], ROMS)
    announce_playing(client, "dev-1", [], ROMS)
    assert client.calls == []


def test_activity_failures_are_swallowed() -> None:
    client = RecordingClient(fail=True)
    announce_playing(client, "dev-1", ["Mario"], ROMS)
    clear_playing(client, "dev-1")
    assert [c[0] for c in client.calls] == ["heartbeat", "clear"]


def test_client_activity_requests() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url.query, "ascii"), request.content))
        return httpx.Response(204 if request.method == "DELETE" else 200, json={})

    config = AppConfig(
        romm=RommConfig(url="http://romm.local", client_token="rmm_token"),
        cache=CacheConfig(enabled=False),
    )
    client = RommApiClient(config, transport=httpx.MockTransport(handler))
    client.send_activity_heartbeat(5, "dev-1")
    client.clear_activity("dev-1")
    client.close()

    assert seen[0][0] == "POST"
    assert b'"rom_id":5' in seen[0][2].replace(b" ", b"")
    assert seen[1][:2] == ("DELETE", "device_id=dev-1")

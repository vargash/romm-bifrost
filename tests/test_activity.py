from __future__ import annotations

import os
from pathlib import Path

import httpx

from bifrost import activity
from bifrost.activity import announce_playing, clear_playing, run_keepalive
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
    assert announce_playing(client, "dev-1", ["Zelda"], ROMS) == 2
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


def test_keepalive_repeats_until_pid_file_changes(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    pid_file.write_text(str(os.getpid()))
    client = RecordingClient()
    ticks = iter(range(100))

    def sleep(_: float) -> None:
        if len(client.calls) == 2:  # the game ended: someone removed our pid
            pid_file.unlink()

    run_keepalive(
        client,
        7,
        "dev-1",
        interval=30,
        sleep=sleep,
        monotonic=lambda: float(next(ticks)),
        pid_file=pid_file,
    )
    assert client.calls == [("heartbeat", 7, "dev-1")] * 2


def test_keepalive_survives_heartbeat_errors_and_has_a_time_limit(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    pid_file.write_text(str(os.getpid()))
    client = RecordingClient(fail=True)
    ticks = iter([0.0, 1.0, 2.0, 99.0])
    run_keepalive(
        client,
        7,
        "dev-1",
        interval=30,
        max_seconds=10,
        sleep=lambda _: None,
        monotonic=lambda: next(ticks),
        pid_file=pid_file,
    )
    assert len(client.calls) == 2


def test_stop_keepalive_ignores_a_recycled_pid(monkeypatch, tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    pid_file.write_text(str(os.getpid()))  # this test process is not a keep-alive
    killed: list[int] = []
    monkeypatch.setattr(activity, "_PID_FILE", pid_file)
    monkeypatch.setattr(activity.os, "kill", lambda pid, sig: killed.append(pid))
    activity.stop_keepalive()
    assert killed == [] and not pid_file.exists()

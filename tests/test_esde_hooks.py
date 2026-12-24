"""ES-DE hook scripts must run Bifrost with or without a ``bifrost`` on PATH."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import pytest

from bifrost import cli


def _run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["/bin/sh", str(script), *args],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        check=False,
    )


def test_fallback_command_is_two_words_not_one_quoted_name(monkeypatch, tmp_path):
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cli.sys, "executable", str(tmp_path / "py thon" / "python"))
    command = cli._hook_command(None)
    assert shlex.split(command) == [str(tmp_path / "py thon" / "python"), "-m", "bifrost"]


def test_prefers_script_next_to_interpreter(monkeypatch, tmp_path):
    (tmp_path / "bifrost").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cli.sys, "executable", str(tmp_path / "python"))
    assert shlex.split(cli._hook_command(None)) == [str(tmp_path / "bifrost")]


@pytest.mark.parametrize("event", ["game-start", "game-end", "quit", "startup"])
def test_generated_script_executes_the_fallback_command(event, tmp_path):
    out = tmp_path / "args.txt"
    stub = tmp_path / "fake python"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{out}"\n', encoding="utf-8")
    stub.chmod(0o755)
    command = f"{shlex.quote(str(stub))} -m bifrost"
    script = tmp_path / "hook.sh"
    script.write_text(cli._esde_script_content(event, command), encoding="utf-8")
    result = _run_script(script, "/roms/n64/game.zip")
    assert result.returncode == 0
    for _ in range(50):
        if out.exists() and "-m bifrost" in out.read_text(encoding="utf-8"):
            break
        subprocess.run(["sleep", "0.1"], check=False)  # noqa: S603, S607
    assert "-m bifrost" in out.read_text(encoding="utf-8")

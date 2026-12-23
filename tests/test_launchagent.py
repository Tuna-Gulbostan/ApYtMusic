"""Tests for macOS LaunchAgent plist generation and isolated install/uninstall lifecycle."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path
from typing import Any

from apyt_music.launchagent import (
    LAUNCHAGENT_LABEL,
    build_launchagent_plist,
    install_launchagent,
    is_launchagent_installed,
    resolve_program_arguments,
    uninstall_launchagent,
)


def test_resolve_program_arguments_prefers_app_bundle_then_venv(tmp_path: Path) -> None:
    fake_app_exec = tmp_path / "ApYtMusic.app" / "Contents" / "MacOS" / "ApYtMusic"
    fake_venv_cli = tmp_path / "proj" / ".venv" / "bin" / "apyt-music"
    fake_venv_cli.parent.mkdir(parents=True)
    fake_venv_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake_venv_cli, 0o755)

    # When .app does not exist, falls back to venv CLI (with --background for silent login start)
    args_fallback = resolve_program_arguments(
        app_executable=fake_app_exec,
        project_dir=tmp_path / "proj",
        venv_executable=fake_venv_cli,
    )
    assert args_fallback == [str(fake_venv_cli), "--background"]

    # When .app executable exists, prefers .app bundle executable
    fake_app_exec.parent.mkdir(parents=True)
    fake_app_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake_app_exec, 0o755)

    args_app = resolve_program_arguments(
        app_executable=fake_app_exec,
        project_dir=tmp_path / "proj",
        venv_executable=fake_venv_cli,
    )
    assert args_app == [str(fake_app_exec), "--background"]


def test_launchagent_install_xml_validity_and_uninstall_in_tmp_path(tmp_path: Path) -> None:
    plist_path = tmp_path / "LaunchAgents" / f"{LAUNCHAGENT_LABEL}.plist"
    log_dir = tmp_path / "Logs"
    fake_app_exec = tmp_path / "ApYtMusic.app" / "Contents" / "MacOS" / "ApYtMusic"
    fake_app_exec.parent.mkdir(parents=True)
    fake_app_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake_app_exec, 0o755)

    commands: list[list[str]] = []

    class _ProcResult:
        returncode = 0
        stderr = ""

    def fake_runner(cmd: list[str], **kwargs: Any) -> _ProcResult:
        commands.append(list(cmd))
        return _ProcResult()

    assert is_launchagent_installed(plist_path) is False

    written = install_launchagent(
        plist_path=plist_path,
        log_dir=log_dir,
        app_executable=fake_app_exec,
        run_launchctl=True,
        runner=fake_runner,
    )
    assert written == plist_path
    assert is_launchagent_installed(plist_path) is True

    parsed = plistlib.loads(plist_path.read_bytes())
    assert parsed["Label"] == LAUNCHAGENT_LABEL
    assert parsed["ProgramArguments"] == [str(fake_app_exec), "--background"]
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["ProcessType"] == "Interactive"
    assert any("bootstrap" in cmd for cmd in commands)

    commands.clear()
    removed = uninstall_launchagent(
        plist_path=plist_path,
        run_launchctl=True,
        runner=fake_runner,
    )
    assert removed is True
    assert is_launchagent_installed(plist_path) is False
    assert any("bootout" in cmd for cmd in commands)

    # Raw plist builder check with working_dir
    raw = build_launchagent_plist(
        program_args=["/usr/bin/python3", "-m", "apyt_music.cli"],
        log_dir=log_dir,
        working_dir=tmp_path,
    )
    doc = plistlib.loads(raw)
    assert doc["WorkingDirectory"] == str(tmp_path)

"""macOS LaunchAgent management for Login Auto-Start (shared by Settings UI and CLI scripts)."""

from __future__ import annotations

import argparse
import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from apyt_music.config import DEFAULT_LOG_DIR

logger = logging.getLogger(__name__)

LAUNCHAGENT_LABEL = "com.apytmusic.agent"
DEFAULT_PLIST_DIR = Path.home() / "Library" / "LaunchAgents"
DEFAULT_PLIST_PATH = DEFAULT_PLIST_DIR / f"{LAUNCHAGENT_LABEL}.plist"
DEFAULT_APP_BUNDLE_EXECUTABLE = Path("/Applications/ApYtMusic.app/Contents/MacOS/ApYtMusic")


def default_project_dir() -> Path:
    """Resolve the repository root when running from a source checkout."""
    return Path(__file__).resolve().parents[2]


def resolve_program_arguments(
    *,
    app_executable: Path = DEFAULT_APP_BUNDLE_EXECUTABLE,
    project_dir: Path | None = None,
    venv_executable: Path | None = None,
) -> list[str]:
    """Select the preferred LaunchAgent executable (.app bundle first, then venv apyt-music)."""
    if app_executable.is_file() and os.access(app_executable, os.X_OK):
        return [str(app_executable), "--background"]

    # Frozen standalone .app bundle running from a non-/Applications folder (e.g. ~/Downloads)
    if getattr(sys, "frozen", False) and os.access(sys.executable, os.X_OK):
        return [sys.executable, "--background"]

    proj = project_dir or default_project_dir()
    venv_cli = venv_executable or (proj / ".venv" / "bin" / "apyt-music")
    if venv_cli.is_file() and os.access(venv_cli, os.X_OK):
        return [str(venv_cli), "--background"]

    venv_py = proj / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        return [str(venv_py), "-m", "apyt_music.cli", "--background"]

    return [sys.executable, "-m", "apyt_music.cli", "--background"]


def build_launchagent_plist(
    *,
    program_args: list[str],
    log_dir: Path = DEFAULT_LOG_DIR,
    working_dir: Path | None = None,
    label: str = LAUNCHAGENT_LABEL,
) -> bytes:
    """Build valid XML plist bytes for the ApYtMusic macOS LaunchAgent."""
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": list(program_args),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Interactive",
        "StandardOutPath": str(log_dir / "stdout.log"),
        "StandardErrorPath": str(log_dir / "stderr.log"),
    }
    if working_dir is not None:
        payload["WorkingDirectory"] = str(working_dir)
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)


def is_launchagent_installed(plist_path: Path = DEFAULT_PLIST_PATH) -> bool:
    """Return True if the LaunchAgent plist exists on disk."""
    return plist_path.is_file()


def install_launchagent(
    *,
    plist_path: Path = DEFAULT_PLIST_PATH,
    log_dir: Path = DEFAULT_LOG_DIR,
    app_executable: Path = DEFAULT_APP_BUNDLE_EXECUTABLE,
    project_dir: Path | None = None,
    venv_executable: Path | None = None,
    label: str = LAUNCHAGENT_LABEL,
    run_launchctl: bool = True,
    runner: Callable[..., Any] = subprocess.run,
) -> Path:
    """Write the LaunchAgent plist and bootstrap it via launchctl."""
    proj = project_dir or default_project_dir()
    prog_args = resolve_program_arguments(
        app_executable=app_executable,
        project_dir=proj,
        venv_executable=venv_executable,
    )
    use_working_dir = None if Path(prog_args[0]) == app_executable else (proj if proj.is_dir() else None)

    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    xml_bytes = build_launchagent_plist(
        program_args=prog_args,
        log_dir=log_dir,
        working_dir=use_working_dir,
        label=label,
    )
    plist_path.write_bytes(xml_bytes)
    os.chmod(plist_path, 0o644)

    if run_launchctl and sys.platform == "darwin":
        gui_domain = f"gui/{os.getuid()}"
        runner(
            ["launchctl", "bootout", gui_domain, str(plist_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        res = runner(
            ["launchctl", "bootstrap", gui_domain, str(plist_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if getattr(res, "returncode", 0) != 0:
            stderr = getattr(res, "stderr", "") or ""
            logger.warning("launchctl bootstrap returned %s: %s", getattr(res, "returncode", "?"), stderr.strip())

    logger.info("Installed LaunchAgent at %s (program=%s)", plist_path, prog_args[0])
    return plist_path


def uninstall_launchagent(
    *,
    plist_path: Path = DEFAULT_PLIST_PATH,
    label: str = LAUNCHAGENT_LABEL,
    run_launchctl: bool = True,
    runner: Callable[..., Any] = subprocess.run,
) -> bool:
    """Boot out and remove the LaunchAgent plist. Returns True if removed."""
    existed = plist_path.is_file()
    if run_launchctl and sys.platform == "darwin":
        gui_domain = f"gui/{os.getuid()}"
        if existed:
            runner(
                ["launchctl", "bootout", gui_domain, str(plist_path)],
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            runner(
                ["launchctl", "bootout", f"{gui_domain}/{label}"],
                capture_output=True,
                text=True,
                check=False,
            )

    if existed:
        plist_path.unlink(missing_ok=True)
        logger.info("Removed LaunchAgent plist %s", plist_path)
    return existed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m apyt_music.launchagent")
    parser.add_argument("action", choices=["install", "uninstall", "status"])
    args = parser.parse_args(argv)

    if args.action == "install":
        path = install_launchagent()
        print(f"Installed and started LaunchAgent: {path}")
        return 0
    if args.action == "uninstall":
        removed = uninstall_launchagent()
        if removed:
            print(f"Stopped and removed LaunchAgent: {DEFAULT_PLIST_PATH}")
        else:
            print(f"LaunchAgent not installed at {DEFAULT_PLIST_PATH}")
        return 0
    installed = is_launchagent_installed()
    print("installed" if installed else "not_installed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

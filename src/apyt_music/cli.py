"""CLI entry point for launching ApYtMusic."""

from __future__ import annotations

import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from apyt_music.apple_music_client import AppleMusicClient
from apyt_music.applescript import MusicController
from apyt_music.cache import TrackCache
from apyt_music.config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_LOG_FILE,
    MigrationError,
    load_config,
    migrate_legacy_credentials,
)
from apyt_music.engine import RadioEngine
from apyt_music.keychain import InMemorySecretStore, KeychainError, KeychainSecretStore, SecretStore
from apyt_music.menubar import run_menubar_app
from apyt_music.models import VALID_PLAYLIST_SIZES, ResumeMode
from apyt_music.notifier import send_notification
from apyt_music.ytm_client import YTMClient


def configure_logging(log_file: Path, verbose: bool = False) -> None:
    """Configure lightweight rotating file + stderr logging."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    file_handler = RotatingFileHandler(
        str(log_file),
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    logging.getLogger("urllib3").setLevel(logging.WARNING)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apyt-music",
        description="Ultra-lightweight macOS menu bar app bridging YouTube Music radio to Apple Music.",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=DEFAULT_CONFIG_DIR,
        help="Directory holding non-secret config.json and SQLite cache (default: ~/.config/apyt-music)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=DEFAULT_LOG_FILE,
        help="Path to rotating log file (default: ~/Library/Logs/ApYtMusic/apyt_music.log)",
    )
    parser.add_argument(
        "--playlist-size",
        type=int,
        choices=list(VALID_PLAYLIST_SIZES),
        default=None,
        help="Override configured radio playlist size (15 or 40).",
    )
    parser.add_argument(
        "--resume-mode",
        choices=[ResumeMode.SMART_SEEK.value, ResumeMode.PAUSE_AND_START_FRESH.value],
        default=None,
        help="Override configured Resume Mode (smart_seek or pause_and_start_fresh).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run event listener and menu bar without calling YTM/Apple Music APIs, Keychain, or Music.app.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run the NSDistributedNotificationCenter + NSRunLoop listener without creating an NSStatusBar item.",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Start quietly in the menu bar without auto-opening the popover on launch (used by LaunchAgent).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    return parser


def filter_launch_args(argv: list[str] | None) -> list[str]:
    """Strip macOS LaunchServices -psn_* arguments before argparse parses CLI flags."""
    raw = list(sys.argv[1:] if argv is None else argv)
    return [arg for arg in raw if not arg.startswith("-psn_")]


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(filter_launch_args(argv))

    configure_logging(args.log_file, verbose=args.verbose)
    logger = logging.getLogger("apyt_music.cli")

    secret_store: SecretStore = InMemorySecretStore() if args.dry_run else KeychainSecretStore()

    if not args.dry_run:
        try:
            migrate_legacy_credentials(args.config_dir, secret_store)
        except (MigrationError, KeychainError) as exc:
            logger.error("Legacy credential migration failed: %s", exc)
            send_notification(
                "ApYtMusic — Keychain Migration Error",
                "Could not migrate legacy credentials",
                "Legacy files were left untouched. Open the log file or run apyt-music-setup.",
            )

    config = load_config(args.config_dir)
    if args.playlist_size is not None:
        config.playlist_size = args.playlist_size
    if args.resume_mode is not None:
        config.resume_mode = ResumeMode(args.resume_mode)

    cache_path: Path | str = ":memory:" if args.dry_run and not args.config_dir.exists() else config.cache_db_path
    cache = TrackCache(cache_path, ttl_days=config.cache_ttl_days)
    cache.purge_expired()

    ytm = YTMClient(secret_store=secret_store)
    apple = AppleMusicClient(
        storefront=config.storefront,
        secret_store=secret_store,
    )
    music = MusicController()

    engine = RadioEngine(
        config=config,
        cache=cache,
        ytm=ytm,
        apple=apple,
        music=music,
        secret_store=secret_store,
        dry_run=args.dry_run,
    )

    return run_menubar_app(
        engine,
        log_file=args.log_file,
        headless=args.headless,
        show_popover_on_launch=not (args.background or args.dry_run or args.headless),
    )


if __name__ == "__main__":
    raise SystemExit(main())

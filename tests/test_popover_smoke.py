"""Headless AppKit smoke test verifying NSPopover, MainPopoverView, and SettingsPopoverView construct cleanly."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from apyt_music.cache import TrackCache
from apyt_music.config import AppConfig
from apyt_music.engine import RadioEngine
from apyt_music.keychain import InMemorySecretStore
from apyt_music.models import AuthError
from apyt_music.ui.state import SettingsTab


class _NoopClient:
    def reload_credentials(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("CI") == "true",
    reason="Requires interactive macOS AppKit WindowServer session",
)
def test_appkit_popover_and_views_construct_and_update_without_exceptions(tmp_path: Path) -> None:
    from apyt_music.ui.popover import ApYtPopoverController

    store = InMemorySecretStore()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cache.add_blacklist(
        normalized_key="artist::blocked track",
        ytm_video_id="vid_blk",
        title="Blocked Track",
        artist="Artist",
    )
    cfg = AppConfig(config_dir=tmp_path, playlist_size=40)
    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=_NoopClient(),  # type: ignore[arg-type]
        apple=_NoopClient(),  # type: ignore[arg-type]
        secret_store=store,
        notify_fn=lambda *_: True,
        dry_run=True,
    )
    try:
        ctrl = ApYtPopoverController.alloc().initWithEngine_logPath_(
            engine,
            str(tmp_path / "apyt.log"),
        )
        assert ctrl is not None
        assert ctrl.popover is not None

        # Force view hierarchy load without opening a visible screen window
        root_view = ctrl.view()
        assert root_view is not None

        # Exercise lifecycle hooks (popoverWillShow_ -> prewarm + refresh, popoverDidClose_ -> stop animations)
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Test Song", "Artist": "Test Artist", "Total Time": 210000}
        )
        ctrl.popoverWillShow_(None)

        # Exercise AuthError banner layout
        engine._handle_auth_error(AuthError("ytm", "Expired session", status_code=401))
        ctrl._refresh_main_on_main_thread()

        # Exercise opening Settings and switching across all 3 tabs + blacklist scroll list
        ctrl.openSettingsClicked_(None)
        for tab in (SettingsTab.GENERAL, SettingsTab.ACCOUNTS, SettingsTab.SYSTEM):
            ctrl._ensure_settings_ui().select_tab(tab)
            ctrl._refresh_settings_on_main_thread()

        ctrl.backToMainClicked_(None)
        ctrl.popoverDidClose_(None)

        # Exercise floating window fallback lifecycle (used on Finder double-click / notch fallback)
        ctrl.showAsFloatingWindow()
        assert ctrl.floating_panel is not None
        assert ctrl.is_shown is True
        ctrl.closeFloatingWindow()
        assert ctrl.is_shown is False
    finally:
        engine.shutdown()


def test_cli_filters_macos_psn_launch_arguments() -> None:
    from apyt_music.cli import build_parser, filter_launch_args

    filtered = filter_launch_args(["-psn_0_1234567", "--dry-run", "--background"])
    assert filtered == ["--dry-run", "--background"]
    parsed = build_parser().parse_args(filtered)
    assert parsed.dry_run is True
    assert parsed.background is True

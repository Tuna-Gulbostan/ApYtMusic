"""Tests for UI presenter snapshots, clipboard Keychain save, and AuthError auto-recovery."""

from __future__ import annotations

import json
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from apyt_music.cache import TrackCache
from apyt_music.config import AppConfig
from apyt_music.debounce import Debouncer
from apyt_music.engine import RadioEngine
from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    ACCOUNT_YTM_BROWSER_AUTH,
    InMemorySecretStore,
)
from apyt_music.models import AppStatus, AuthError, TrackInfo, YTMTrack
from apyt_music.ui.state import (
    CredentialManager,
    SettingsTab,
    StatusDotColor,
    build_main_view_snapshot,
    map_status_dot_color,
    parse_ytm_clipboard_text,
)


class _SyncExec(ThreadPoolExecutor):
    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        fut: Future[Any] = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except Exception as exc:
            fut.set_exception(exc)
        return fut


class _StubYTM:
    def __init__(self, fail_auth: bool = False) -> None:
        self.fail_auth = fail_auth
        self.reloaded = 0

    def reload_credentials(self) -> None:
        self.reloaded += 1

    def search_song(self, track: TrackInfo, limit: int = 8) -> YTMTrack | None:
        if self.fail_auth:
            raise AuthError("ytm", "Expired cookie", status_code=401)
        return YTMTrack("v1", track.name, track.artist, duration_ms=200_000)

    def get_chained_radio_tracks(self, seed_video_id: str, **kwargs) -> list[YTMTrack]:
        return [
            YTMTrack(f"vid_{i}", f"Track {i}", f"Artist{i}", duration_ms=200_000)
            for i in range(8)
        ]

    def close(self) -> None:
        pass


class _StubApple:
    def __init__(self) -> None:
        self.reloaded = 0

    def reload_credentials(self) -> None:
        self.reloaded += 1

    def search_songs(self, term: str, **kwargs):
        from apyt_music.models import AppleTrack

        parts = term.split(" ", 1)
        return [AppleTrack(f"cid_{abs(hash(term)) % 10000}", parts[-1], parts[0], duration_ms=200_000)]

    def find_or_create_playlist(self, name: str, **kwargs) -> str:
        return "p.1"

    def replace_playlist_tracks(self, playlist_id: str, catalog_ids: list[str], **kwargs) -> None:
        pass

    def close(self) -> None:
        pass


class _StubMusic:
    def wait_for_playlist_sync(self, *args, **kwargs) -> bool:
        return True

    def play_playlist(self, *args, **kwargs) -> bool:
        return True


def test_status_dot_mapping_and_snapshot_states(tmp_path: Path) -> None:
    assert map_status_dot_color(AppStatus.IDLE) == StatusDotColor.GREEN
    assert map_status_dot_color(AppStatus.READY_STANDBY) == StatusDotColor.GREEN
    assert map_status_dot_color(AppStatus.PREWARMING) == StatusDotColor.BLUE
    assert map_status_dot_color(AppStatus.UPDATING) == StatusDotColor.BLUE
    assert map_status_dot_color(AppStatus.PAUSED) == StatusDotColor.ORANGE
    assert map_status_dot_color(AppStatus.AUTH_ERROR) == StatusDotColor.RED

    store = InMemorySecretStore()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    ytm = _StubYTM()
    apple = _StubApple()
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=_StubMusic(),  # type: ignore[arg-type]
        secret_store=store,
        standby_debouncer=Debouncer(0.0),
        executor=_SyncExec(max_workers=1),
        match_executor=_SyncExec(max_workers=1),
        notify_fn=lambda *_: True,
    )
    try:
        # Idle with no track playing
        snap0 = build_main_view_snapshot(engine)
        assert snap0.dot_color == StatusDotColor.GREEN
        assert snap0.show_auth_banner is False
        assert snap0.track_title == "Not Playing in Music.app"
        assert snap0.secondary_actions_enabled is False
        assert snap0.primary_button_title == "Start Radio"

        # Track playing + radio built -> Up Next 5 populated
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Track 0", "Artist": "Artist0", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        snap1 = build_main_view_snapshot(engine)
        assert snap1.has_playing_track is True
        assert snap1.track_title == "Track 0"
        assert snap1.secondary_actions_enabled is True
        assert len(snap1.up_next_lines) == 5
        assert snap1.up_next_lines[0] == "1. Track 1 — Artist1"
        assert snap1.last_radio_line is not None and "matched" in snap1.last_radio_line

        # Pause state -> Orange dot & Resume button
        engine.set_paused(True)
        snap_paused = build_main_view_snapshot(engine)
        assert snap_paused.dot_color == StatusDotColor.ORANGE
        assert snap_paused.pause_button_title == "Resume"
    finally:
        engine.shutdown()


def test_clipboard_ytm_parsing_and_auth_error_auto_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    store = InMemorySecretStore()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    ytm = _StubYTM(fail_auth=True)
    apple = _StubApple()
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=_StubMusic(),  # type: ignore[arg-type]
        secret_store=store,
        standby_debouncer=Debouncer(0.0),
        executor=_SyncExec(max_workers=1),
        match_executor=_SyncExec(max_workers=1),
        notify_fn=lambda *_: True,
    )
    try:
        # Trigger YTM AuthError -> engine enters AUTH_ERROR and pauses automatically
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Song A", "Artist": "Artist A", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        assert engine.status == AppStatus.AUTH_ERROR
        assert engine.paused is True
        assert engine.auth_error_service == "ytm"

        snap_err = build_main_view_snapshot(engine)
        assert snap_err.show_auth_banner is True
        assert "YouTube Music" in snap_err.auth_banner_text
        assert snap_err.auth_target_tab == SettingsTab.ACCOUNTS

        cred_mgr = CredentialManager(engine, store)
        assert cred_mgr.account_statuses()["ytm"] == "Expired"

        # Parse RAW HTTP headers from clipboard -> saved strictly to SecretStore (zero disk files!)
        raw_headers = (
            "Accept: */*\n"
            "Cookie: __Secure-3PAPISID=synthetic_abc/123; SID=synthetic_sid\n"
            "Origin: https://music.youtube.com\n"
            "X-Goog-AuthUser: 0\n"
        )
        parsed = parse_ytm_clipboard_text(raw_headers)
        assert "cookie" in json.loads(parsed)

        ok, msg = cred_mgr.save_and_verify_ytm_clipboard(
            raw_headers,
            validate_fn=lambda s: bool(s.get(ACCOUNT_YTM_BROWSER_AUTH)),
        )
        assert ok is True
        assert "Verified" in msg
        assert store.get(ACCOUNT_YTM_BROWSER_AUTH) is not None
        assert not (tmp_path / "browser.json").exists()

        # Auto-recovery: AuthError cleared and engine resumed automatically!
        assert engine.status == AppStatus.IDLE
        assert engine.paused is False
        assert ytm.reloaded >= 1
        assert cred_mgr.account_statuses()["ytm"] == "Configured"

        # Now test Apple Music token save + Bearer auto-refresh recovery
        engine._handle_auth_error(
            AuthError("apple_music", "Apple Music media-user-token expired", status_code=401)
        )
        assert engine.status == AppStatus.AUTH_ERROR
        assert cred_mgr.account_statuses()["apple_user"] == "Expired"

        ok_ap, _ = cred_mgr.save_and_verify_apple_user_token(
            "fresh_media_user_token",
            bearer_fetch_fn=lambda: "eyJ_synthetic_bearer",
            validate_fn=lambda s: s.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN) == "fresh_media_user_token",
        )
        assert ok_ap is True
        assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == "eyJ_synthetic_bearer"
        assert engine.status == AppStatus.IDLE
        assert engine.paused is False
        assert apple.reloaded >= 1
    finally:
        engine.shutdown()

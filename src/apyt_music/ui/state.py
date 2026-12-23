"""Pure-Python presenter state and in-app Keychain credential workflows (headless-testable)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from apyt_music.apple_music_client import AppleMusicClient, fetch_public_apple_bearer_token
from apyt_music.config import (
    has_apple_credentials,
    has_ytm_credentials,
    save_apple_credentials,
    save_ytm_browser_auth,
)
from apyt_music.engine import RadioEngine
from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    InMemorySecretStore,
    SecretStore,
)
from apyt_music.models import AppStatus, AuthError
from apyt_music.ytm_client import YTMClient

logger = logging.getLogger(__name__)


class StatusDotColor(str, Enum):
    """Semantic status dot colors for the popover header."""

    GREEN = "green"
    BLUE = "blue"
    ORANGE = "orange"
    RED = "red"


class SettingsTab(int, Enum):
    """Tab indices in the in-popover Settings view."""

    GENERAL = 0
    ACCOUNTS = 1
    SYSTEM = 2


@dataclass(frozen=True, slots=True)
class MainViewSnapshot:
    """Immutable view-model snapshot for rendering the Main Card view."""

    dot_color: StatusDotColor
    status_subtitle: str
    show_auth_banner: bool
    auth_banner_text: str
    auth_failed_service: str
    auth_target_tab: SettingsTab
    track_title: str
    track_artist: str
    has_playing_track: bool
    primary_button_title: str
    primary_button_spinning: bool
    primary_button_enabled: bool
    secondary_actions_enabled: bool
    today_telemetry_line: str
    last_radio_line: str | None
    up_next_lines: list[str]
    pause_button_title: str


def map_status_dot_color(status: AppStatus) -> StatusDotColor:
    """Map AppStatus to its semantic header indicator color."""
    if status in (AppStatus.IDLE, AppStatus.READY_STANDBY):
        return StatusDotColor.GREEN
    if status in (AppStatus.PREWARMING, AppStatus.UPDATING):
        return StatusDotColor.BLUE
    if status == AppStatus.PAUSED:
        return StatusDotColor.ORANGE
    return StatusDotColor.RED


def format_status_subtitle(status: AppStatus, detail: str, playlist_size: int) -> str:
    """Format a compact one-line status subtitle for the popover header."""
    if status == AppStatus.UPDATING:
        return f"Updating ({playlist_size} tracks)…"
    if status == AppStatus.PREWARMING:
        return "Pre-warming…"
    if status == AppStatus.READY_STANDBY:
        return "Ready (Hot-Standby)"
    if status == AppStatus.PAUSED:
        return "Paused"
    if status == AppStatus.AUTH_ERROR:
        return "Auth Error"
    if detail:
        return f"Idle • {detail}"
    return "Idle"


def format_auth_banner_text(service: str, message: str) -> str:
    """Build concise, actionable Auth Error banner copy."""
    if service == "ytm":
        return "YouTube Music session expired — paste fresh request headers."
    if service == "apple_music":
        if "bearer" in message.lower() and "media-user-token" not in message.lower():
            return "Apple Music Bearer token refresh failed — refresh in Settings."
        return "Apple Music media-user-token expired — update in Settings."
    return message or "Authentication expired — update credentials in Settings."


def build_main_view_snapshot(engine: RadioEngine) -> MainViewSnapshot:
    """Compute a complete MainViewSnapshot from the live RadioEngine state."""
    status = engine.status
    detail = engine.status_detail
    size = engine.playlist_size
    paused = engine.paused
    track = engine.last_track
    failed_service = engine.auth_error_service
    failed_msg = engine.auth_error_message

    has_track = bool(track is not None and track.is_valid)
    if has_track and track is not None:
        track_title = track.name
        track_artist = track.artist or "Unknown Artist"
    else:
        track_title = "Not Playing in Music.app"
        track_artist = "Play a track in Music.app to seed radio"

    if status == AppStatus.UPDATING:
        primary_title = f"Building {size}-track Radio…"
        spinning = True
        primary_enabled = False
    elif status == AppStatus.READY_STANDBY:
        primary_title = "Start Radio (Ready ⚡)"
        spinning = False
        primary_enabled = True
    else:
        primary_title = "Start Radio"
        spinning = False
        primary_enabled = True

    up_next_entries = engine.get_up_next_preview(limit=5)
    up_next_lines = [
        f"{idx}. {entry.title} — {entry.artist}" if entry.artist else f"{idx}. {entry.title}"
        for idx, entry in enumerate(up_next_entries, start=1)
    ]

    show_banner = status == AppStatus.AUTH_ERROR
    banner_text = format_auth_banner_text(failed_service, failed_msg) if show_banner else ""

    return MainViewSnapshot(
        dot_color=map_status_dot_color(status),
        status_subtitle=format_status_subtitle(status, detail, size),
        show_auth_banner=show_banner,
        auth_banner_text=banner_text,
        auth_failed_service=failed_service,
        auth_target_tab=SettingsTab.ACCOUNTS,
        track_title=track_title,
        track_artist=track_artist,
        has_playing_track=has_track,
        primary_button_title=primary_title,
        primary_button_spinning=spinning,
        primary_button_enabled=primary_enabled,
        secondary_actions_enabled=has_track and status != AppStatus.UPDATING,
        today_telemetry_line=engine.get_today_telemetry_summary(),
        last_radio_line=engine.get_last_radio_summary(),
        up_next_lines=up_next_lines,
        pause_button_title="Resume" if paused else "Pause",
    )


def parse_ytm_clipboard_text(raw_text: str) -> str:
    """Parse RAW browser request headers or JSON auth content into validated browser auth JSON."""
    stripped = (raw_text or "").strip()
    if not stripped:
        raise ValueError("Clipboard is empty. Copy YouTube Music Request Headers first.")
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError("Clipboard JSON must be a non-empty object.")
        return json.dumps(parsed, indent=2, ensure_ascii=False)

    import ytmusicapi

    return ytmusicapi.setup(headers_raw=stripped)


class CredentialManager:
    """Handles in-app Keychain credential updates, live validation, and AuthError auto-recovery."""

    def __init__(
        self,
        engine: RadioEngine,
        secret_store: SecretStore | None = None,
    ) -> None:
        self._engine = engine
        self._store: SecretStore = (
            secret_store
            if secret_store is not None
            else (engine.secret_store if engine.secret_store is not None else InMemorySecretStore())
        )

    @property
    def secret_store(self) -> SecretStore:
        return self._store

    def account_statuses(self) -> dict[str, str]:
        """Return safe status labels ('Configured' / 'Missing' / 'Expired') without exposing secrets."""
        err_svc = self._engine.auth_error_service if self._engine.status == AppStatus.AUTH_ERROR else ""

        if err_svc == "ytm":
            ytm_state = "Expired"
        elif has_ytm_credentials(self._store):
            ytm_state = "Configured"
        else:
            ytm_state = "Missing"

        if err_svc == "apple_music":
            apple_user_state = "Expired"
        elif has_apple_credentials(self._store):
            apple_user_state = "Configured"
        else:
            apple_user_state = "Missing"

        bearer_present = bool((self._store.get(ACCOUNT_APPLE_BEARER_TOKEN) or "").strip())
        apple_bearer_state = "Configured" if bearer_present else "Auto-Fetch Ready"

        return {
            "ytm": ytm_state,
            "apple_user": apple_user_state,
            "apple_bearer": apple_bearer_state,
        }

    def save_and_verify_ytm_clipboard(
        self,
        clipboard_text: str,
        *,
        validate_fn: Callable[[SecretStore], bool] | None = None,
    ) -> tuple[bool, str]:
        """Parse clipboard YTM headers/JSON, store in Keychain, validate live, and auto-recover."""
        try:
            browser_json = parse_ytm_clipboard_text(clipboard_text)
            save_ytm_browser_auth(browser_json, self._store)
        except Exception as exc:
            return False, f"Invalid headers: {exc}"

        self._engine.reload_credentials()

        try:
            if validate_fn is not None:
                ok = bool(validate_fn(self._store))
            else:
                client = YTMClient(secret_store=self._store)
                try:
                    ok = client.validate_auth()
                finally:
                    client.close()
        except AuthError as exc:
            return False, f"Saved, but YTM rejected auth: {exc.message}"
        except Exception as exc:
            return False, f"Saved, but validation failed: {exc}"

        if not ok:
            return False, "Saved, but YouTube Music account check returned empty."

        self._engine.recover_from_auth_error(service="ytm")
        return True, "✓ Verified & saved to Keychain"

    def save_and_verify_apple_user_token(
        self,
        user_token: str,
        *,
        validate_fn: Callable[[SecretStore], bool] | None = None,
        bearer_fetch_fn: Callable[[], str] | None = None,
    ) -> tuple[bool, str]:
        """Save Apple media-user-token to Keychain, ensure Bearer token, validate, and auto-recover."""
        cleaned = (user_token or "").strip()
        if not cleaned:
            return False, "Paste a non-empty Media-User-Token first."

        try:
            save_apple_credentials(self._store, media_user_token=cleaned)
            if not (self._store.get(ACCOUNT_APPLE_BEARER_TOKEN) or "").strip():
                fetcher = bearer_fetch_fn or fetch_public_apple_bearer_token
                fresh_bearer = fetcher()
                save_apple_credentials(self._store, bearer_token=fresh_bearer)
        except Exception as exc:
            return False, f"Keychain/Bearer error: {exc}"

        self._engine.reload_credentials()

        try:
            if validate_fn is not None:
                ok = bool(validate_fn(self._store))
            else:
                client = AppleMusicClient(
                    storefront=self._engine.config.storefront,
                    secret_store=self._store,
                )
                try:
                    ok = client.validate_auth()
                finally:
                    client.close()
        except AuthError as exc:
            return False, f"Token rejected: {exc.message}"
        except Exception as exc:
            return False, f"Saved, but validation failed: {exc}"

        if not ok:
            return False, "Saved, but Apple Music storefront check returned empty."

        self._engine.recover_from_auth_error(service="apple_music")
        return True, "✓ Verified & saved to Keychain"

    def auto_refresh_apple_bearer(
        self,
        *,
        bearer_fetch_fn: Callable[[], str] | None = None,
        validate_fn: Callable[[SecretStore], bool] | None = None,
    ) -> tuple[bool, str]:
        """Fetch public Apple Music Bearer JWT from music.apple.com, save to Keychain, and verify."""
        fetcher = bearer_fetch_fn or fetch_public_apple_bearer_token
        try:
            fresh_bearer = fetcher()
            save_apple_credentials(self._store, bearer_token=fresh_bearer)
        except Exception as exc:
            return False, f"Auto-refresh failed: {exc}"

        self._engine.reload_credentials()

        if has_apple_credentials(self._store):
            try:
                if validate_fn is not None:
                    ok = bool(validate_fn(self._store))
                else:
                    client = AppleMusicClient(
                        storefront=self._engine.config.storefront,
                        secret_store=self._store,
                    )
                    try:
                        ok = client.validate_auth()
                    finally:
                        client.close()
                if ok:
                    self._engine.recover_from_auth_error(service="apple_music")
                    return True, "✓ Bearer refreshed & verified"
                return False, "Bearer updated, but storefront check failed."
            except Exception as exc:
                return False, f"Bearer updated, but user token failed: {exc}"

        return True, "✓ Bearer JWT refreshed in Keychain"

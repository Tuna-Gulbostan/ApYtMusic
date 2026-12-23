"""Configuration management and fail-safe Keychain migration for ApYtMusic.

`config.json` stores ONLY non-secret preferences (storefront, playlist_size,
resume_mode, hot_standby_enabled, etc.). All credentials live in macOS Keychain
via `SecretStore` (never written to disk).
"""

from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    ACCOUNT_YTM_BROWSER_AUTH,
    SecretStore,
)
from apyt_music.models import VALID_COOLDOWN_DAYS, VALID_PLAYLIST_SIZES, ResumeMode

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "apyt-music"
DEFAULT_LOG_DIR = Path.home() / "Library" / "Logs" / "ApYtMusic"
DEFAULT_LOG_FILE = DEFAULT_LOG_DIR / "apyt_music.log"

LEGACY_SECRET_CONFIG_KEYS: tuple[str, ...] = ("bearer_token", "media_user_token")


class MigrationError(RuntimeError):
    """Raised when migrating legacy plaintext credentials to Keychain fails."""


def normalize_playlist_size(value: Any, default: int = 40) -> int:
    """Coerce configured playlist size to one of VALID_PLAYLIST_SIZES (15 or 40)."""
    try:
        size = int(value)
    except (TypeError, ValueError):
        return default
    return size if size in VALID_PLAYLIST_SIZES else default


def normalize_cooldown_days(value: Any, default: int = 0) -> int:
    """Coerce configured anti-repetition cooldown days to (0, 2, 5), defaulting strictly to 0 (Off)."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        return default
    return days if days in VALID_COOLDOWN_DAYS else default


@dataclass(slots=True)
class AppConfig:
    """Non-secret application settings persisted to config.json."""

    storefront: str = "tr"
    playlist_name: str = "YTM Live Radio"
    playlist_size: int = 40
    resume_mode: ResumeMode = ResumeMode.SMART_SEEK
    hot_standby_enabled: bool = False
    hot_standby_delay_seconds: float = 6.0
    scrobble_enabled: bool = True
    cooldown_days: int = 0
    prewarm_ttl_seconds: float = 120.0
    cache_ttl_days: int = 30
    sync_max_wait_seconds: float = 10.0
    hotkey_enabled: bool = True
    config_dir: Path = DEFAULT_CONFIG_DIR

    @property
    def config_path(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def cache_db_path(self) -> Path:
        return self.config_dir / "cache.sqlite3"

    def to_dict(self) -> dict[str, Any]:
        """Serialize ONLY non-secret preferences (never includes tokens or cookies)."""
        return {
            "storefront": self.storefront,
            "playlist_name": self.playlist_name,
            "playlist_size": normalize_playlist_size(self.playlist_size),
            "resume_mode": self.resume_mode.value,
            "hot_standby_enabled": bool(self.hot_standby_enabled),
            "hot_standby_delay_seconds": float(self.hot_standby_delay_seconds),
            "scrobble_enabled": bool(self.scrobble_enabled),
            "cooldown_days": normalize_cooldown_days(self.cooldown_days),
            "prewarm_ttl_seconds": float(self.prewarm_ttl_seconds),
            "cache_ttl_days": int(self.cache_ttl_days),
            "sync_max_wait_seconds": float(self.sync_max_wait_seconds),
            "hotkey_enabled": bool(self.hotkey_enabled),
        }


def ensure_secure_dir(path: Path) -> None:
    """Create a directory with strict 0700 permissions."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def write_secure_file(path: Path, content: str) -> None:
    """Write file content atomically with strict 0600 permissions."""
    ensure_secure_dir(path.parent)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp_path, path)
    os.chmod(path, 0o600)


def enforce_secure_permissions(path: Path) -> None:
    """Tighten permissions on an existing config file to 0600 if needed."""
    if not path.exists():
        return
    current_mode = stat.S_IMODE(path.stat().st_mode)
    if current_mode & 0o077:
        logger.warning(
            "Tightening overly permissive file mode %o on %s to 0600",
            current_mode,
            path,
        )
        os.chmod(path, 0o600)


def secure_delete_file(path: Path) -> None:
    """Overwrite file contents with zeros, flush, and remove it from disk."""
    if not path.is_file():
        return
    try:
        size = path.stat().st_size
        if size > 0:
            with path.open("r+b") as fh:
                fh.seek(0)
                fh.write(b"\x00" * size)
                fh.flush()
                os.fsync(fh.fileno())
    except OSError as exc:
        logger.debug("Zero-overwrite before unlink failed on %s: %s", path.name, exc)
    path.unlink(missing_ok=True)


def load_config(config_dir: Path = DEFAULT_CONFIG_DIR) -> AppConfig:
    """Load non-secret AppConfig from config_dir/config.json, returning defaults if absent."""
    cfg = AppConfig(config_dir=config_dir)
    config_path = cfg.config_path
    if not config_path.is_file():
        return cfg

    enforce_secure_permissions(config_path)

    with config_path.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = json.load(fh)

    resume_raw = str(raw.get("resume_mode", ResumeMode.SMART_SEEK.value)).strip().lower()
    resume_mode = (
        ResumeMode.PAUSE_AND_START_FRESH
        if resume_raw == ResumeMode.PAUSE_AND_START_FRESH.value
        else ResumeMode.SMART_SEEK
    )

    return AppConfig(
        storefront=str(raw.get("storefront", "tr")).strip().lower() or "tr",
        playlist_name=str(raw.get("playlist_name", "YTM Live Radio")).strip() or "YTM Live Radio",
        playlist_size=normalize_playlist_size(raw.get("playlist_size", 40)),
        resume_mode=resume_mode,
        hot_standby_enabled=bool(raw.get("hot_standby_enabled", False)),
        hot_standby_delay_seconds=float(raw.get("hot_standby_delay_seconds", 6.0)),
        scrobble_enabled=bool(raw.get("scrobble_enabled", True)),
        cooldown_days=normalize_cooldown_days(raw.get("cooldown_days", 0)),
        prewarm_ttl_seconds=float(raw.get("prewarm_ttl_seconds", 120.0)),
        cache_ttl_days=int(raw.get("cache_ttl_days", 30)),
        sync_max_wait_seconds=float(raw.get("sync_max_wait_seconds", 10.0)),
        hotkey_enabled=bool(raw.get("hotkey_enabled", True)),
        config_dir=config_dir,
    )


def save_config(config: AppConfig) -> Path:
    """Persist non-secret AppConfig to config.json with strict 0600 permissions."""
    payload = json.dumps(config.to_dict(), indent=2, ensure_ascii=False) + "\n"
    write_secure_file(config.config_path, payload)
    return config.config_path


# ------------------------------------------------------------------
# Keychain Credential Helpers & Safe One-Time Legacy Migration
# ------------------------------------------------------------------


def has_ytm_credentials(store: SecretStore) -> bool:
    """Return True if YouTube Music browser auth JSON is stored in SecretStore."""
    val = store.get(ACCOUNT_YTM_BROWSER_AUTH)
    return bool(val and len(val.strip()) > 2)


def has_apple_credentials(store: SecretStore) -> bool:
    """Return True if Apple Music media-user-token is stored in SecretStore."""
    val = store.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN)
    return bool(val and val.strip())


def save_ytm_browser_auth(json_content: str, store: SecretStore) -> None:
    """Validate and save YouTube Music browser auth JSON strictly to SecretStore."""
    parsed = json.loads(json_content)
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("YouTube Music browser auth JSON must be a non-empty JSON object.")
    formatted = json.dumps(parsed, indent=2, ensure_ascii=False)
    store.set(ACCOUNT_YTM_BROWSER_AUTH, formatted)


def save_apple_credentials(
    store: SecretStore,
    *,
    media_user_token: str | None = None,
    bearer_token: str | None = None,
) -> None:
    """Persist Apple Music tokens strictly to SecretStore."""
    if media_user_token is not None and media_user_token.strip():
        store.set(ACCOUNT_APPLE_MEDIA_USER_TOKEN, media_user_token.strip())
    if bearer_token is not None and bearer_token.strip():
        cleaned = bearer_token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        if cleaned:
            store.set(ACCOUNT_APPLE_BEARER_TOKEN, cleaned)


def migrate_legacy_credentials(config_dir: Path, store: SecretStore) -> bool:
    """Atomically migrate legacy plaintext files into Keychain with read-back verification.

    Checks for:
      - `config_dir/browser.json`
      - `media_user_token` / `bearer_token` keys in `config_dir/config.json`

    Safety guarantees:
      1. Writes all discovered secrets into `store`.
      2. Reads EVERY written secret back from `store` and verifies exact equality.
      3. ONLY after 100% read-back verification succeeds: strips secret keys from
         `config.json` (rewritten atomically with 0600 permissions) and securely
         deletes `browser.json`.
      4. On ANY write or verification error, leaves all disk files untouched and
         raises `MigrationError` so no credentials are ever lost.

    Returns True if migration was performed, False if no legacy secrets existed.
    """
    browser_path = config_dir / "browser.json"
    config_path = config_dir / "config.json"

    has_browser_file = browser_path.is_file()
    raw_config: dict[str, Any] | None = None
    has_legacy_config_keys = False

    if config_path.is_file():
        with config_path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            raw_config = loaded
            has_legacy_config_keys = any(k in raw_config for k in LEGACY_SECRET_CONFIG_KEYS)

    if not has_browser_file and not has_legacy_config_keys:
        return False

    pending: dict[str, str] = {}

    if has_browser_file:
        raw_browser = browser_path.read_text(encoding="utf-8").strip()
        if raw_browser:
            try:
                parsed_browser = json.loads(raw_browser)
            except json.JSONDecodeError as exc:
                raise MigrationError(
                    f"Legacy browser.json contains invalid JSON; aborting migration: {exc}"
                ) from exc
            pending[ACCOUNT_YTM_BROWSER_AUTH] = json.dumps(parsed_browser, indent=2, ensure_ascii=False)

    if has_legacy_config_keys and raw_config is not None:
        user_tok = str(raw_config.get("media_user_token") or "").strip()
        bearer_tok = str(raw_config.get("bearer_token") or "").strip()
        if bearer_tok.lower().startswith("bearer "):
            bearer_tok = bearer_tok[7:].strip()
        if user_tok:
            pending[ACCOUNT_APPLE_MEDIA_USER_TOKEN] = user_tok
        if bearer_tok:
            pending[ACCOUNT_APPLE_BEARER_TOKEN] = bearer_tok

    # Step 1: Write all secrets to Keychain
    for account, secret_val in pending.items():
        try:
            store.set(account, secret_val)
        except Exception as exc:
            logger.error("Failed writing legacy secret account=%r to Keychain; aborting cleanup.", account)
            raise MigrationError(
                f"Failed to store {account!r} in Keychain ({exc}). Legacy files were left untouched."
            ) from exc

    # Step 2: Read-back verification (exact equality check before touching disk!)
    for account, expected_val in pending.items():
        try:
            readback = store.get(account)
        except Exception as exc:
            logger.error("Failed reading back secret account=%r from Keychain; aborting cleanup.", account)
            raise MigrationError(
                f"Failed to verify {account!r} in Keychain ({exc}). Legacy files were left untouched."
            ) from exc

        if readback != expected_val:
            logger.error("Read-back verification mismatch for account=%r; aborting cleanup.", account)
            raise MigrationError(
                f"Keychain read-back verification failed for {account!r}. Legacy files were left untouched."
            )

    # Step 3: Cleanup disk files ONLY after all verifications succeeded
    if has_legacy_config_keys and raw_config is not None:
        cleaned_config = {k: v for k, v in raw_config.items() if k not in LEGACY_SECRET_CONFIG_KEYS}
        write_secure_file(config_path, json.dumps(cleaned_config, indent=2, ensure_ascii=False) + "\n")

    if has_browser_file:
        secure_delete_file(browser_path)

    logger.info(
        "Successfully migrated %d legacy credential(s) to macOS Keychain and removed plaintext disk secrets.",
        len(pending),
    )
    return True

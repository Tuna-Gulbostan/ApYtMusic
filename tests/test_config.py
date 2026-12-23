"""Tests for non-secret config storage, 0600 permissions, and atomic legacy Keychain migration."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from apyt_music.config import (
    AppConfig,
    MigrationError,
    enforce_secure_permissions,
    load_config,
    migrate_legacy_credentials,
    save_config,
)
from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    ACCOUNT_YTM_BROWSER_AUTH,
    InMemorySecretStore,
    KeychainError,
)
from apyt_music.models import ResumeMode


def test_config_saved_with_0600_and_contains_no_secrets(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "apyt-music"
    cfg = AppConfig(
        storefront="tr",
        playlist_size=15,
        resume_mode=ResumeMode.PAUSE_AND_START_FRESH,
        hot_standby_enabled=True,
        config_dir=cfg_dir,
    )
    cfg_path = save_config(cfg)

    assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "bearer_token" not in raw
    assert "media_user_token" not in raw
    assert "mode" not in raw

    loaded = load_config(cfg_dir)
    assert loaded.storefront == "tr"
    assert loaded.playlist_size == 15
    assert loaded.resume_mode == ResumeMode.PAUSE_AND_START_FRESH
    assert loaded.hot_standby_enabled is True


def test_phase1_defaults_and_legacy_config_compatibility(tmp_path: Path) -> None:
    default_cfg = load_config(tmp_path / "missing")
    assert default_cfg.playlist_size == 40
    assert default_cfg.resume_mode == ResumeMode.SMART_SEEK
    assert default_cfg.hot_standby_enabled is False
    assert default_cfg.hot_standby_delay_seconds == 6.0

    cfg_dir = tmp_path / "legacy"
    cfg_dir.mkdir()
    legacy_path = cfg_dir / "config.json"
    legacy_path.write_text(
        json.dumps(
            {
                "mode": "auto",
                "radio_queue_size": 15,
                "extend_threshold": 2,
                "playlist_size": 999,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(legacy_path, 0o600)

    loaded = load_config(cfg_dir)
    assert loaded.playlist_size == 40
    assert loaded.resume_mode == ResumeMode.SMART_SEEK
    assert loaded.hot_standby_enabled is False


def test_legacy_migration_moves_secrets_verifies_readback_and_cleans_disk(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "apyt-music"
    cfg_dir.mkdir()
    browser_path = cfg_dir / "browser.json"
    config_path = cfg_dir / "config.json"

    browser_payload = {"cookie": "SID=synthetic", "x-goog-authuser": "0"}
    browser_path.write_text(json.dumps(browser_payload), encoding="utf-8")
    config_path.write_text(
        json.dumps(
            {
                "bearer_token": "Bearer eyJlegacy_bearer",
                "media_user_token": "legacy_user_tok",
                "storefront": "tr",
                "playlist_size": 15,
                "hot_standby_enabled": True,
            }
        ),
        encoding="utf-8",
    )

    store = InMemorySecretStore()
    migrated = migrate_legacy_credentials(cfg_dir, store)
    assert migrated is True

    # Secrets stored in Keychain
    assert json.loads(store.get(ACCOUNT_YTM_BROWSER_AUTH) or "{}") == browser_payload
    assert store.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN) == "legacy_user_tok"
    assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == "eyJlegacy_bearer"

    # browser.json deleted; config.json rewritten with 0600 and secrets stripped
    assert not browser_path.exists()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    remaining_cfg = json.loads(config_path.read_text(encoding="utf-8"))
    assert "bearer_token" not in remaining_cfg
    assert "media_user_token" not in remaining_cfg
    assert remaining_cfg["storefront"] == "tr"
    assert remaining_cfg["playlist_size"] == 15
    assert remaining_cfg["hot_standby_enabled"] is True

    # Second run is a no-op
    assert migrate_legacy_credentials(cfg_dir, store) is False


def test_legacy_migration_aborts_and_preserves_files_on_keychain_write_failure(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "apyt-music"
    cfg_dir.mkdir()
    browser_path = cfg_dir / "browser.json"
    config_path = cfg_dir / "config.json"

    browser_path.write_text('{"cookie": "SID=keep_me"}', encoding="utf-8")
    orig_cfg = json.dumps({"bearer_token": "b1", "media_user_token": "u1", "storefront": "tr"})
    config_path.write_text(orig_cfg, encoding="utf-8")

    class FailingWriteStore(InMemorySecretStore):
        def set(self, account: str, value: str) -> None:
            raise KeychainError("User denied Keychain access", status=-128)

    with pytest.raises(MigrationError):
        migrate_legacy_credentials(cfg_dir, FailingWriteStore())

    # Neither file was touched or deleted!
    assert browser_path.is_file()
    assert json.loads(browser_path.read_text(encoding="utf-8")) == {"cookie": "SID=keep_me"}
    assert config_path.read_text(encoding="utf-8") == orig_cfg


def test_legacy_migration_aborts_and_preserves_files_on_readback_mismatch(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "apyt-music"
    cfg_dir.mkdir()
    browser_path = cfg_dir / "browser.json"
    config_path = cfg_dir / "config.json"

    browser_path.write_text('{"cookie": "SID=keep_me"}', encoding="utf-8")
    orig_cfg = json.dumps({"bearer_token": "b1", "media_user_token": "u1", "storefront": "tr"})
    config_path.write_text(orig_cfg, encoding="utf-8")

    class CorruptReadbackStore(InMemorySecretStore):
        def get(self, account: str) -> str | None:
            val = super().get(account)
            return (val + "_corrupted") if val is not None else None

    with pytest.raises(MigrationError):
        migrate_legacy_credentials(cfg_dir, CorruptReadbackStore())

    # Disk files preserved intact because read-back verification failed!
    assert browser_path.is_file()
    assert config_path.read_text(encoding="utf-8") == orig_cfg


def test_enforce_secure_permissions_tightens_loose_file(tmp_path: Path) -> None:
    secret = tmp_path / "config.json"
    secret.write_text("{}", encoding="utf-8")
    os.chmod(secret, 0o644)

    enforce_secure_permissions(secret)
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600


def test_phase3_scrobble_and_cooldown_defaults_strictly_off(tmp_path: Path) -> None:
    default_cfg = load_config(tmp_path / "fresh")
    assert default_cfg.scrobble_enabled is True
    assert default_cfg.cooldown_days == 0  # STRICTLY OFF BY DEFAULT

    cfg = AppConfig(
        config_dir=tmp_path / "saved",
        scrobble_enabled=False,
        cooldown_days=5,
    )
    save_config(cfg)
    reloaded = load_config(tmp_path / "saved")
    assert reloaded.scrobble_enabled is False
    assert reloaded.cooldown_days == 5

    # Invalid cooldown value falls back safely to 0 (Off)
    bad_dir = tmp_path / "bad_cd"
    bad_dir.mkdir()
    p = bad_dir / "config.json"
    p.write_text(json.dumps({"cooldown_days": 99}), encoding="utf-8")
    os.chmod(p, 0o600)
    assert load_config(bad_dir).cooldown_days == 0

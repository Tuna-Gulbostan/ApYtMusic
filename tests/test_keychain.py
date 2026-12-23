"""Tests for SecretStore contract, macOS Security.framework bindings, and in-memory YTMClient auth."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    ACCOUNT_YTM_BROWSER_AUTH,
    InMemorySecretStore,
    KeychainSecretStore,
    SecretStore,
)
from apyt_music.models import AuthError
from apyt_music.ytm_client import YTMClient


def test_in_memory_secret_store_contract() -> None:
    store = InMemorySecretStore()
    assert isinstance(store, SecretStore)

    # Missing key returns None and delete returns False
    assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) is None
    assert store.delete(ACCOUNT_APPLE_BEARER_TOKEN) is False

    # Set and get
    store.set(ACCOUNT_APPLE_BEARER_TOKEN, "tok_v1")
    store.set(ACCOUNT_APPLE_MEDIA_USER_TOKEN, "user_v1")
    assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == "tok_v1"
    assert store.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN) == "user_v1"

    # Update existing key
    store.set(ACCOUNT_APPLE_BEARER_TOKEN, "tok_v2")
    assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == "tok_v2"

    # Delete existing key
    assert store.delete(ACCOUNT_APPLE_BEARER_TOKEN) is True
    assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) is None
    assert store.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN) == "user_v1"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Security.framework only")
def test_keychain_secret_store_native_bindings_load_without_touching_keychain() -> None:
    store = KeychainSecretStore()
    assert isinstance(store, SecretStore)
    assert store.service == "com.apytmusic.credentials"
    assert store.verify_bindings() is True


def test_ytm_client_initializes_in_memory_from_keychain_without_disk_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    # Synthetic browser auth payload matching ytmusicapi's expected Browser headers
    synthetic_browser_auth = {
        "accept": "*/*",
        "authorization": "SAPISIDHASH 1700000000_0123456789abcdef",
        "content-type": "application/json",
        "cookie": "__Secure-3PAPISID=synthetic_test_cookie_value/ABC123; SID=fake",
        "origin": "https://music.youtube.com",
        "x-goog-authuser": "0",
    }
    store = InMemorySecretStore({ACCOUNT_YTM_BROWSER_AUTH: json.dumps(synthetic_browser_auth)})

    ytm_client = YTMClient(secret_store=store)
    try:
        inner = ytm_client._ensure_client()
        assert inner is not None
        assert inner.auth_type.name == "BROWSER"
        # Confirm ZERO files were created on disk in tmp_path
        assert list(tmp_path.iterdir()) == []
    finally:
        ytm_client.close()


def test_ytm_client_raises_auth_error_when_keychain_missing() -> None:
    empty_store = InMemorySecretStore()
    ytm_client = YTMClient(secret_store=empty_store)
    try:
        with pytest.raises(AuthError) as exc_info:
            ytm_client._ensure_client()
        assert exc_info.value.service == "ytm"
        assert exc_info.value.status_code == 401
    finally:
        ytm_client.close()

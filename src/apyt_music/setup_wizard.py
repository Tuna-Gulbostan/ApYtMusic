"""Interactive CLI setup wizard storing credentials securely in macOS Keychain."""

from __future__ import annotations

import getpass
import json
import subprocess
import sys
from pathlib import Path

import ytmusicapi

from apyt_music.apple_music_client import (
    AppleMusicClient,
    BearerRefreshError,
    fetch_public_apple_bearer_token,
)
from apyt_music.config import (
    DEFAULT_CONFIG_DIR,
    MigrationError,
    ensure_secure_dir,
    has_apple_credentials,
    has_ytm_credentials,
    load_config,
    migrate_legacy_credentials,
    save_apple_credentials,
    save_config,
    save_ytm_browser_auth,
)
from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    KEYCHAIN_SERVICE,
    KeychainError,
    KeychainSecretStore,
    SecretStore,
)
from apyt_music.models import VALID_PLAYLIST_SIZES, AuthError
from apyt_music.ytm_client import YTMClient


def _read_clipboard() -> str:
    """Read raw text from macOS clipboard via pbpaste (avoids Terminal's 1024-byte line limit)."""
    try:
        proc = subprocess.run(
            ["pbpaste"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _read_ytm_headers() -> str:
    """Read YTM headers from clipboard (Enter) or stdin multiline fallback."""
    print("\nCopy the YouTube Music Request Headers (Cmd+C), then press [Enter] to read from clipboard.")
    choice = input("  [Enter] Read from clipboard (recommended) / [p] Manual paste: ").strip().lower()
    if choice != "p":
        clip = _read_clipboard()
        if clip:
            print(f"  Read {len(clip)} characters from clipboard.")
            return clip
        print("  Clipboard is empty; switching to manual paste.")
    return _read_multiline("\nPaste raw YouTube Music request headers (or browser.json content):")


def _read_multiline(prompt: str) -> str:
    print(prompt)
    print("(Finish by pressing Enter on an empty line twice, or Ctrl-D)")
    lines: list[str] = []
    empty_streak = 0
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == "":
            empty_streak += 1
            if empty_streak >= 2 and lines:
                break
        else:
            empty_streak = 0
        lines.append(line)
    return "\n".join(lines).strip()


def _parse_ytm_input(raw_text: str) -> str:
    """Accept either JSON browser auth content or raw copied HTTP request headers."""
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        return json.dumps(parsed, indent=2)
    return ytmusicapi.setup(headers_raw=stripped)


def run_wizard(
    config_dir: Path = DEFAULT_CONFIG_DIR,
    *,
    secret_store: SecretStore | None = None,
) -> int:
    store = secret_store or KeychainSecretStore()

    print("=" * 68)
    print("  ApYtMusic — macOS Keychain Credential Setup & Validation Wizard")
    print("=" * 68)
    print(f"Secrets are stored in macOS Keychain (service: {KEYCHAIN_SERVICE}).")
    print(f"Non-secret preferences are stored in: {config_dir / 'config.json'} (mode 0600)")
    print("NOTE: If macOS prompts for Keychain access on first run, click 'Always Allow'")
    print("      so background LaunchAgent startup works seamlessly.")
    print()

    ensure_secure_dir(config_dir)

    # Migrate any legacy plaintext files into Keychain first
    try:
        if migrate_legacy_credentials(config_dir, store):
            print("Migrated legacy plaintext credentials into macOS Keychain and removed old files.\n")
    except (MigrationError, KeychainError) as exc:
        print(f"ERROR during legacy credential migration: {exc}")
        return 1

    cfg = load_config(config_dir)

    # 1. YouTube Music browser auth -> Keychain
    print("[1/3] YouTube Music Authentication (Keychain: ytm_browser_auth)")
    print("  1. Open https://music.youtube.com in your browser (signed in).")
    print("  2. Open DevTools -> Network -> filter for 'browse' (POST) and navigate in the app.")
    print("  3. Copy the full Request Headers (must include 'Cookie' and 'X-Goog-AuthUser').")
    if has_ytm_credentials(store):
        keep_ytm = input("  Existing YouTube Music credentials found in Keychain. Keep them? [Y/n]: ").strip().lower()
    else:
        keep_ytm = "n"

    if keep_ytm == "n":
        raw_headers = _read_ytm_headers()
        if not raw_headers:
            print("  Skipped YouTube Music setup (no input provided).")
        else:
            try:
                browser_json_str = _parse_ytm_input(raw_headers)
                save_ytm_browser_auth(browser_json_str, store)
                print("  Saved YouTube Music credentials to macOS Keychain (no file written to disk).")
            except Exception as exc:
                print(f"  ERROR: Could not save YouTube Music credentials: {exc}")
                return 1

    # 2. Apple Music Web API tokens -> Keychain
    print("\n[2/3] Apple Music Web API Credentials (Keychain)")
    print("  1. Open https://music.apple.com in Safari/Chrome (signed in).")
    print("  2. Open DevTools -> Network -> pick any request to amp-api.music.apple.com.")
    print("  3. Copy the 'Media-User-Token' header (Bearer token is optional — auto-fetched if omitted).")

    if has_apple_credentials(store):
        keep_apple = input("  Existing Apple Music tokens found in Keychain. Keep them? [Y/n]: ").strip().lower()
    else:
        keep_apple = "n"

    if keep_apple == "n":
        user_token = getpass.getpass("  Apple Music Media-User-Token (hidden): ").strip()
        bearer = getpass.getpass(
            "  Apple Music Bearer token (hidden — press Enter to auto-fetch from music.apple.com): "
        ).strip()
        if bearer.lower().startswith("bearer "):
            bearer = bearer[7:].strip()

        if not bearer:
            print("  Auto-fetching public Apple Music Bearer token from music.apple.com...")
            try:
                bearer = fetch_public_apple_bearer_token()
                print("  Successfully fetched and validated public Apple Music Bearer token.")
            except BearerRefreshError as exc:
                print(f"  WARNING: Auto-fetch failed ({exc}). You can re-run setup to enter it manually.")
                bearer = ""

        try:
            save_apple_credentials(
                store,
                media_user_token=user_token or None,
                bearer_token=bearer or None,
            )
            print("  Saved Apple Music tokens to macOS Keychain.")
        except KeychainError as exc:
            print(f"  ERROR: Could not write Apple Music tokens to Keychain: {exc}")
            return 1
    elif not store.get(ACCOUNT_APPLE_BEARER_TOKEN):
        print("  Auto-fetching missing public Apple Music Bearer token from music.apple.com...")
        try:
            fresh_bearer = fetch_public_apple_bearer_token()
            save_apple_credentials(store, bearer_token=fresh_bearer)
            print("  Saved auto-fetched Apple Music Bearer token to macOS Keychain.")
        except BearerRefreshError as exc:
            print(f"  WARNING: Bearer auto-fetch failed: {exc}")

    sf = input(f"  Apple Music storefront country code [{cfg.storefront}]: ").strip().lower()
    if sf:
        cfg.storefront = sf

    size_in = input(f"  Default radio playlist size (15 or 40) [{cfg.playlist_size}]: ").strip()
    if size_in.isdigit() and int(size_in) in VALID_PLAYLIST_SIZES:
        cfg.playlist_size = int(size_in)

    saved_cfg = save_config(cfg)
    print(f"  Saved non-secret preferences to {saved_cfg} (0600 permissions).")

    # 3. Live validation
    print("\n[3/3] Validating credentials from macOS Keychain...")
    ytm_ok = False
    apple_ok = False

    if has_ytm_credentials(store):
        ytm = YTMClient(secret_store=store)
        try:
            ytm_ok = ytm.validate_auth()
            print(f"  YouTube Music: {'OK' if ytm_ok else 'FAILED'}")
        except AuthError as exc:
            print(f"  YouTube Music: AUTH ERROR — {exc}")
        except Exception as exc:
            print(f"  YouTube Music: ERROR — {exc}")
        finally:
            ytm.close()
    else:
        print("  YouTube Music: NOT CONFIGURED")

    if has_apple_credentials(store):
        apple = AppleMusicClient(
            storefront=cfg.storefront,
            secret_store=store,
        )
        try:
            apple_ok = apple.validate_auth()
            print(f"  Apple Music:   {'OK' if apple_ok else 'FAILED'}")
        except AuthError as exc:
            print(f"  Apple Music:   AUTH ERROR — {exc}")
        except Exception as exc:
            print(f"  Apple Music:   ERROR — {exc}")
        finally:
            apple.close()
    else:
        print("  Apple Music:   NOT CONFIGURED")

    print()
    if ytm_ok and apple_ok:
        print("All credentials validated! Start ApYtMusic with: .venv/bin/apyt-music")
        return 0

    print("Setup saved, but one or more API checks failed. Re-run apyt-music-setup to update tokens.")
    return 1


def main() -> int:
    try:
        return run_wizard()
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())

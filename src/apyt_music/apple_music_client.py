"""Apple Music Web API client with Keychain auth, pooled sessions, and single-flight Bearer auto-refresh."""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    SecretStore,
)
from apyt_music.models import AppleTrack, AuthError

if TYPE_CHECKING:
    import requests

logger = logging.getLogger(__name__)

APPLE_MUSIC_API_BASE = "https://amp-api.music.apple.com"
APPLE_MUSIC_WEB_ORIGIN = "https://music.apple.com"

_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)

# Matches Apple Music frontend JS bundles (/assets/index~<hash>.js or /assets/index<hash>.js)
_JS_BUNDLE_RE = re.compile(
    r"""(?:https://music\.apple\.com)?(/assets/index(?:~[^"'\s<>]+|[^"'\s<>]*)\.js)""",
    re.I,
)
_APPLE_JWT_RE = re.compile(r"eyJhbGciOiJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class BearerRefreshError(RuntimeError):
    """Raised when scraping the public Apple Music web Bearer JWT fails."""


def _b64url_decode_json(segment: str) -> dict[str, Any] | None:
    if not segment:
        return None
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode((segment + padding).encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def is_valid_apple_jwt(token: str) -> bool:
    """Validate that `token` is a well-formed 3-part base64url JWT with valid JSON header & payload."""
    if not token or not _APPLE_JWT_RE.fullmatch(token):
        return False
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return False

    header = _b64url_decode_json(parts[0])
    payload = _b64url_decode_json(parts[1])
    if header is None or payload is None:
        return False

    alg = header.get("alg")
    if not isinstance(alg, str) or not alg.strip():
        return False

    has_exp = "exp" in payload and isinstance(payload["exp"], (int, float))
    has_iss = "iss" in payload and isinstance(payload["iss"], str) and bool(payload["iss"].strip())
    return has_exp or has_iss


def fetch_public_apple_bearer_token(
    session: requests.Session | None = None,
    *,
    timeout: tuple[float, float] = (5.0, 10.0),
) -> str:
    """Fetch the current public Apple Music web Bearer JWT from music.apple.com's JS bundle."""
    owns_session = session is None
    if session is None:
        import requests as req_lib

        session = req_lib.Session()

    try:
        page_resp = session.get(
            APPLE_MUSIC_WEB_ORIGIN,
            headers={
                "User-Agent": _BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            timeout=timeout,
        )
        if page_resp.status_code != 200:
            raise BearerRefreshError(
                f"GET {APPLE_MUSIC_WEB_ORIGIN} returned HTTP {page_resp.status_code}"
            )

        raw_paths = _JS_BUNDLE_RE.findall(page_resp.text)
        if not raw_paths:
            raise BearerRefreshError("Could not locate Apple Music frontend JS bundle URL in HTML")

        # Prioritize /assets/index~*.js bundles first, deduplicated in order
        seen: set[str] = set()
        ordered_paths: list[str] = []
        for path in sorted(raw_paths, key=lambda p: 0 if "index~" in p else 1):
            if path not in seen:
                seen.add(path)
                ordered_paths.append(path)

        for rel_path in ordered_paths[:4]:
            bundle_url = f"{APPLE_MUSIC_WEB_ORIGIN}{rel_path}"
            js_resp = session.get(
                bundle_url,
                headers={
                    "User-Agent": _BROWSER_USER_AGENT,
                    "Accept": "application/javascript,*/*;q=0.8",
                    "Referer": f"{APPLE_MUSIC_WEB_ORIGIN}/",
                },
                timeout=timeout,
            )
            if js_resp.status_code != 200:
                continue

            for candidate in _APPLE_JWT_RE.findall(js_resp.text):
                if is_valid_apple_jwt(candidate):
                    return candidate

        raise BearerRefreshError("No valid Apple Music JWT found in frontend JS bundle")
    except BearerRefreshError:
        raise
    except Exception as exc:
        raise BearerRefreshError(f"Failed fetching public Apple Music Bearer token: {exc}") from exc
    finally:
        if owns_session:
            session.close()


class AppleMusicClient:
    """Lightweight HTTP client for Apple Music catalog search and library playlist management."""

    def __init__(
        self,
        bearer_token: str = "",
        media_user_token: str = "",
        storefront: str = "tr",
        *,
        secret_store: SecretStore | None = None,
        session: requests.Session | None = None,
        timeout: tuple[float, float] = (5.0, 10.0),
        refresh_cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._secret_store = secret_store
        self._storefront = storefront.strip().lower() or "tr"
        self._timeout = timeout
        self._refresh_cooldown_seconds = float(refresh_cooldown_seconds)
        self._clock = clock

        self._session = session
        self._owns_session = session is None
        self._session_lock = threading.Lock()

        self._token_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._last_refresh_at: float | None = None

        stored_bearer = bearer_token.strip()
        if stored_bearer.lower().startswith("bearer "):
            stored_bearer = stored_bearer[7:].strip()
        stored_user = media_user_token.strip()

        self._bearer_token = stored_bearer
        self._media_user_token = stored_user
        # Defer Keychain reads until the first API request so GUI startup never blocks on Keychain prompts
        self._credentials_loaded = secret_store is None or bool(stored_bearer and stored_user)

    def reload_credentials(self) -> None:
        """Reload Apple Music tokens from SecretStore (e.g., after re-running setup)."""
        if self._secret_store is None:
            return
        with self._token_lock:
            bearer = (self._secret_store.get(ACCOUNT_APPLE_BEARER_TOKEN) or "").strip()
            if bearer.lower().startswith("bearer "):
                bearer = bearer[7:].strip()
            user_tok = (self._secret_store.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN) or "").strip()
            self._bearer_token = bearer
            self._media_user_token = user_tok
            self._credentials_loaded = True
            self._last_refresh_at = None

    def _get_tokens(self) -> tuple[str, str]:
        with self._token_lock:
            if not self._credentials_loaded and self._secret_store is not None:
                if not self._bearer_token:
                    bearer = (self._secret_store.get(ACCOUNT_APPLE_BEARER_TOKEN) or "").strip()
                    if bearer.lower().startswith("bearer "):
                        bearer = bearer[7:].strip()
                    self._bearer_token = bearer
                if not self._media_user_token:
                    self._media_user_token = (
                        self._secret_store.get(ACCOUNT_APPLE_MEDIA_USER_TOKEN) or ""
                    ).strip()
                self._credentials_loaded = True
            return self._bearer_token, self._media_user_token

    def _build_api_headers(self, bearer: str, user_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {bearer}",
            "Music-User-Token": user_token,
            "Origin": APPLE_MUSIC_WEB_ORIGIN,
            "Referer": f"{APPLE_MUSIC_WEB_ORIGIN}/",
            "Accept": "application/json",
            "User-Agent": _BROWSER_USER_AGENT,
        }

    def _ensure_session(self) -> requests.Session:
        if self._session is None:
            with self._session_lock:
                if self._session is None:
                    import requests as req_lib
                    from requests.adapters import HTTPAdapter

                    sess = req_lib.Session()
                    adapter = HTTPAdapter(pool_connections=6, pool_maxsize=6)
                    sess.mount("https://", adapter)
                    sess.mount("http://", adapter)
                    self._session = sess
        return self._session

    def close(self) -> None:
        if self._owns_session and self._session is not None:
            self._session.close()
            self._session = None

    def _refresh_bearer_single_flight(self, failed_token: str) -> str:
        """Refresh the public Apple Music Bearer token once across concurrent workers."""
        with self._refresh_lock:
            current_bearer, _ = self._get_tokens()
            # Another worker already refreshed while we waited on the lock!
            if current_bearer and current_bearer != failed_token:
                return current_bearer

            now = self._clock()
            if (
                self._last_refresh_at is not None
                and (now - self._last_refresh_at) < self._refresh_cooldown_seconds
            ):
                raise AuthError(
                    "apple_music",
                    "Apple Music media-user-token has expired and needs refresh via apyt-music-setup.",
                    status_code=401,
                )

            logger.info("Apple Music returned 401; auto-refreshing public Bearer token from music.apple.com")
            try:
                fresh_token = fetch_public_apple_bearer_token(
                    self._ensure_session(),
                    timeout=self._timeout,
                )
            except BearerRefreshError as exc:
                raise AuthError(
                    "apple_music",
                    f"Apple Music Bearer auto-refresh failed ({exc}). Please update tokens manually via apyt-music-setup.",
                    status_code=401,
                ) from exc

            if self._secret_store is not None:
                try:
                    self._secret_store.set(ACCOUNT_APPLE_BEARER_TOKEN, fresh_token)
                except Exception as exc:
                    logger.warning("Could not persist refreshed Apple Bearer token to Keychain: %s", exc)

            with self._token_lock:
                self._bearer_token = fresh_token
            self._last_refresh_at = self._clock()
            logger.info("Successfully refreshed Apple Music public Bearer token.")
            return fresh_token

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        bearer, user_token = self._get_tokens()
        if not user_token:
            raise AuthError(
                "apple_music",
                "Apple Music media-user-token is not configured. Run apyt-music-setup.",
                status_code=401,
            )

        if not bearer:
            bearer = self._refresh_bearer_single_flight(failed_token="")

        session = self._ensure_session()
        url = path if path.startswith("http") else f"{APPLE_MUSIC_API_BASE}{path}"
        extra_headers = dict(kwargs.pop("headers", None) or {})
        kwargs.setdefault("timeout", self._timeout)

        headers = self._build_api_headers(bearer, user_token)
        headers.update(extra_headers)
        resp = session.request(method, url, headers=headers, **kwargs)

        if resp.status_code == 401:
            fresh_bearer = self._refresh_bearer_single_flight(failed_token=bearer)
            retry_headers = self._build_api_headers(fresh_bearer, user_token)
            retry_headers.update(extra_headers)
            retry_resp = session.request(method, url, headers=retry_headers, **kwargs)
            if retry_resp.status_code in (401, 403):
                raise AuthError(
                    "apple_music",
                    "Apple Music media-user-token has expired and needs refresh via apyt-music-setup.",
                    status_code=retry_resp.status_code,
                )
            return retry_resp

        if resp.status_code == 403:
            raise AuthError(
                "apple_music",
                "Apple Music media-user-token has expired or was rejected (HTTP 403). Please refresh via apyt-music-setup.",
                status_code=403,
            )

        return resp

    def validate_auth(self) -> bool:
        """Validate bearer_token and media_user_token against /v1/me/storefront."""
        resp = self._request("GET", "/v1/me/storefront")
        resp.raise_for_status()
        data = resp.json()
        return bool(data.get("data"))

    def search_songs(
        self,
        term: str,
        *,
        storefront: str | None = None,
        limit: int = 10,
    ) -> list[AppleTrack]:
        """Search Apple Music catalog for songs matching term."""
        sf = (storefront or self._storefront).lower()
        resp = self._request(
            "GET",
            f"/v1/catalog/{sf}/search",
            params={"types": "songs", "term": term, "limit": limit},
        )
        resp.raise_for_status()
        payload = resp.json()
        songs = payload.get("results", {}).get("songs", {}).get("data", [])

        tracks: list[AppleTrack] = []
        for item in songs:
            attrs = item.get("attributes") or {}
            cid = str(item.get("id", "")).strip()
            name = str(attrs.get("name", "")).strip()
            if not cid or not name:
                continue
            tracks.append(
                AppleTrack(
                    catalog_id=cid,
                    title=name,
                    artist=str(attrs.get("artistName", "")).strip(),
                    album=str(attrs.get("albumName", "")).strip(),
                    duration_ms=int(attrs.get("durationInMillis") or 0),
                )
            )
        return tracks

    def find_or_create_playlist(
        self,
        name: str,
        cached_playlist_id: str | None = None,
    ) -> str:
        """Locate the managed playlist in the user's library, creating it once if absent."""
        if cached_playlist_id:
            resp = self._request("GET", f"/v1/me/library/playlists/{cached_playlist_id}")
            if resp.status_code == 200:
                items = resp.json().get("data") or []
                if items:
                    attrs = items[0].get("attributes") or {}
                    if attrs.get("name") == name:
                        return cached_playlist_id
            elif resp.status_code != 404:
                resp.raise_for_status()

        next_url: str | None = "/v1/me/library/playlists"
        params: dict[str, Any] | None = {"limit": 100}
        while next_url:
            resp = self._request("GET", next_url, params=params)
            resp.raise_for_status()
            payload = resp.json()
            for pl in payload.get("data") or []:
                attrs = pl.get("attributes") or {}
                if attrs.get("name") == name and pl.get("id"):
                    return str(pl["id"])
            next_url = payload.get("next")
            params = None

        create_resp = self._request(
            "POST",
            "/v1/me/library/playlists",
            json={
                "attributes": {
                    "name": name,
                    "description": "Personalized YouTube Music radio managed by ApYtMusic",
                }
            },
        )
        create_resp.raise_for_status()
        created = create_resp.json().get("data") or []
        if not created or not created[0].get("id"):
            raise RuntimeError("Apple Music API did not return a playlist ID after creation.")
        playlist_id = str(created[0]["id"])
        logger.info("Created managed Apple Music playlist %r (id=%s)", name, playlist_id)
        return playlist_id

    def replace_playlist_tracks(
        self,
        playlist_id: str,
        catalog_ids: list[str],
        *,
        clear_local_callback: Callable[[], bool] | None = None,
    ) -> None:
        """Replace all tracks in the managed library playlist cleanly without duplicating playlists."""
        if not catalog_ids:
            return

        body = {"data": [{"id": cid, "type": "songs"} for cid in catalog_ids]}

        put_resp = self._request(
            "PUT",
            f"/v1/me/library/playlists/{playlist_id}/tracks",
            json=body,
        )
        if put_resp.status_code in (200, 201, 204):
            return

        if put_resp.status_code not in (400, 404, 405):
            put_resp.raise_for_status()

        logger.debug(
            "PUT tracks returned %d; falling back to clear + POST for playlist %s",
            put_resp.status_code,
            playlist_id,
        )
        cleared = self._clear_playlist_tracks_api(playlist_id)
        if not cleared and clear_local_callback is not None:
            clear_local_callback()

        self.append_playlist_tracks(playlist_id, catalog_ids)

    def _clear_playlist_tracks_api(self, playlist_id: str) -> bool:
        """Best-effort removal of existing library tracks via amp-api DELETE."""
        try:
            list_resp = self._request(
                "GET",
                f"/v1/me/library/playlists/{playlist_id}/tracks",
                params={"limit": 100},
            )
            if list_resp.status_code == 404:
                return True
            if list_resp.status_code != 200:
                return False

            tracks = list_resp.json().get("data") or []
            if not tracks:
                return True

            lib_ids = [str(t["id"]) for t in tracks if t.get("id")]
            if not lib_ids:
                return True

            del_resp = self._request(
                "DELETE",
                f"/v1/me/library/playlists/{playlist_id}/tracks",
                params={"ids[library-songs]": ",".join(lib_ids)},
            )
            return del_resp.status_code in (200, 204)
        except AuthError:
            raise
        except Exception as exc:
            logger.debug("API track clear fallback failed: %s", exc)
            return False

    def append_playlist_tracks(self, playlist_id: str, catalog_ids: list[str]) -> None:
        """Append catalog song IDs to the managed playlist."""
        if not catalog_ids:
            return
        body = {"data": [{"id": cid, "type": "songs"} for cid in catalog_ids]}
        resp = self._request(
            "POST",
            f"/v1/me/library/playlists/{playlist_id}/tracks",
            json=body,
        )
        resp.raise_for_status()

    def rate_song(self, catalog_id: str, value: int = 1) -> None:
        """Set user rating on an Apple Music catalog song (1 = Love/Favorite, -1 = Dislike)."""
        if value not in (1, -1):
            raise ValueError(f"Apple Music rating value must be 1 or -1, got {value}")
        cid = catalog_id.strip()
        if not cid:
            raise ValueError("catalog_id must be non-empty")
        resp = self._request(
            "PUT",
            f"/v1/me/ratings/songs/{cid}",
            json={"type": "rating", "attributes": {"value": value}},
        )
        resp.raise_for_status()

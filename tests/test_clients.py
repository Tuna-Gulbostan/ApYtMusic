"""Tests for AppleMusicClient (pooled HTTPAdapter, single-flight Bearer refresh) and YTMClient."""

from __future__ import annotations

import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable
from urllib.parse import urlparse

import pytest
import requests
from requests.adapters import BaseAdapter, HTTPAdapter

from apyt_music.apple_music_client import (
    AppleMusicClient,
    BearerRefreshError,
    fetch_public_apple_bearer_token,
    is_valid_apple_jwt,
)
from apyt_music.keychain import (
    ACCOUNT_APPLE_BEARER_TOKEN,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    InMemorySecretStore,
)
from apyt_music.models import AuthError, TrackInfo, YTMTrack
from apyt_music.ytm_client import YTMClient


def _make_fake_jwt(header: dict[str, Any], payload: dict[str, Any], sig: str = "FakeSig123456") -> str:
    def _enc(obj: dict[str, Any]) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{_enc(header)}.{_enc(payload)}.{sig}"


VALID_OLD_JWT = _make_fake_jwt({"alg": "ES256", "kid": "OLD"}, {"iss": "APPLE", "exp": 1700000000})
VALID_FRESH_JWT = _make_fake_jwt({"alg": "ES256", "kid": "NEW"}, {"iss": "APPLE", "exp": 1900000000})


class MockHTTPAdapter(BaseAdapter):
    """Lightweight requests transport adapter supporting JSON or raw text responses."""

    def __init__(
        self,
        handler: Callable[[requests.PreparedRequest], tuple[int, dict[str, Any] | str | None]],
    ) -> None:
        super().__init__()
        self._handler = handler

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        status, payload = self._handler(request)
        resp = requests.Response()
        resp.status_code = status
        resp.url = request.url or ""
        resp.request = request
        if isinstance(payload, dict):
            resp._content = json.dumps(payload).encode("utf-8")
            resp.headers["Content-Type"] = "application/json"
        elif isinstance(payload, str):
            resp._content = payload.encode("utf-8")
            resp.headers["Content-Type"] = "text/plain; charset=utf-8"
        else:
            resp._content = b""
        return resp

    def close(self) -> None:
        pass


def _make_mock_session(
    handler: Callable[[requests.PreparedRequest], tuple[int, dict[str, Any] | str | None]],
) -> requests.Session:
    sess = requests.Session()
    adapter = MockHTTPAdapter(handler)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


def test_apple_client_pool_size_supports_parallel_workers() -> None:
    client = AppleMusicClient(VALID_OLD_JWT, "user_tok", storefront="tr")
    try:
        sess = client._ensure_session()
        adapter = sess.get_adapter("https://amp-api.music.apple.com")
        assert isinstance(adapter, HTTPAdapter)
        assert adapter._pool_connections == 6
        assert adapter._pool_maxsize == 6
    finally:
        client.close()


def test_apple_client_search_and_playlist_replace_fallback() -> None:
    calls: list[tuple[str, str]] = []

    def handler(req: requests.PreparedRequest) -> tuple[int, dict[str, Any] | str | None]:
        path = urlparse(req.url or "").path
        method = req.method or ""
        calls.append((method, path))
        if path == "/v1/catalog/tr/search":
            return 200, {
                "results": {
                    "songs": {
                        "data": [
                            {
                                "id": "111222",
                                "attributes": {
                                    "name": "Lose Yourself to Dance",
                                    "artistName": "Daft Punk",
                                    "albumName": "Random Access Memories",
                                    "durationInMillis": 353000,
                                },
                            }
                        ]
                    }
                }
            }
        if method == "GET" and path == "/v1/me/library/playlists":
            return 200, {
                "data": [
                    {"id": "p.EXISTING", "attributes": {"name": "YTM Live Radio"}},
                ]
            }
        if method == "PUT" and path == "/v1/me/library/playlists/p.EXISTING/tracks":
            return 405, None
        if method == "GET" and path == "/v1/me/library/playlists/p.EXISTING/tracks":
            return 200, {"data": [{"id": "i.old1"}]}
        if method == "DELETE" and path == "/v1/me/library/playlists/p.EXISTING/tracks":
            return 204, None
        if method == "POST" and path == "/v1/me/library/playlists/p.EXISTING/tracks":
            body = json.loads((req.body or b"").decode() if isinstance(req.body, bytes) else str(req.body))
            assert body == {"data": [{"id": "111222", "type": "songs"}]}
            return 204, None
        return 404, None

    sess = _make_mock_session(handler)
    client = AppleMusicClient(VALID_OLD_JWT, "user_tok", storefront="tr", session=sess)
    try:
        songs = client.search_songs("Daft Punk Lose Yourself to Dance")
        assert len(songs) == 1
        assert songs[0].catalog_id == "111222"

        pid = client.find_or_create_playlist("YTM Live Radio")
        assert pid == "p.EXISTING"

        client.replace_playlist_tracks(pid, ["111222"])
        assert ("PUT", "/v1/me/library/playlists/p.EXISTING/tracks") in calls
        assert ("DELETE", "/v1/me/library/playlists/p.EXISTING/tracks") in calls
        assert ("POST", "/v1/me/library/playlists/p.EXISTING/tracks") in calls
    finally:
        sess.close()


def test_apple_auto_bearer_refresh_on_401_persists_to_keychain_and_retries() -> None:
    store = InMemorySecretStore(
        {
            ACCOUNT_APPLE_BEARER_TOKEN: VALID_OLD_JWT,
            ACCOUNT_APPLE_MEDIA_USER_TOKEN: "valid_user_tok",
        }
    )
    leaked_headers: list[dict[str, str]] = []

    def handler(req: requests.PreparedRequest) -> tuple[int, dict[str, Any] | str | None]:
        parsed = urlparse(req.url or "")
        if parsed.netloc == "music.apple.com":
            # Confirm user tokens are NEVER leaked to public frontend requests
            leaked_headers.append(
                {k: v for k, v in req.headers.items() if k.lower() in ("authorization", "music-user-token")}
            )
            if parsed.path in ("", "/"):
                return 200, '<html><script type="module" src="/assets/index~abc123.js"></script></html>'
            if parsed.path == "/assets/index~abc123.js":
                return 200, f'const d="{VALID_FRESH_JWT}";'
            return 404, None

        auth = req.headers.get("Authorization", "")
        if auth == f"Bearer {VALID_OLD_JWT}":
            return 401, None
        if auth == f"Bearer {VALID_FRESH_JWT}":
            return 200, {
                "results": {
                    "songs": {
                        "data": [
                            {
                                "id": "777",
                                "attributes": {
                                    "name": "Instant Crush",
                                    "artistName": "Daft Punk",
                                    "durationInMillis": 337000,
                                },
                            }
                        ]
                    }
                }
            }
        return 401, None

    sess = _make_mock_session(handler)
    client = AppleMusicClient(storefront="tr", secret_store=store, session=sess)
    try:
        songs = client.search_songs("Daft Punk Instant Crush")
        assert len(songs) == 1
        assert songs[0].catalog_id == "777"
        assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == VALID_FRESH_JWT
        assert all(not h for h in leaked_headers)
    finally:
        sess.close()


def test_single_flight_bearer_refresh_across_five_parallel_workers() -> None:
    store = InMemorySecretStore(
        {
            ACCOUNT_APPLE_BEARER_TOKEN: VALID_OLD_JWT,
            ACCOUNT_APPLE_MEDIA_USER_TOKEN: "valid_user_tok",
        }
    )
    lock = threading.Lock()
    html_fetches = 0
    js_fetches = 0
    # Barrier ensures all 5 threads hit 401 simultaneously before any refresh completes!
    barrier = threading.Barrier(5, timeout=5.0)

    def handler(req: requests.PreparedRequest) -> tuple[int, dict[str, Any] | str | None]:
        nonlocal html_fetches, js_fetches
        parsed = urlparse(req.url or "")
        if parsed.netloc == "music.apple.com":
            if parsed.path in ("", "/"):
                with lock:
                    html_fetches += 1
                time.sleep(0.05)  # Hold lock briefly so all sibling workers queue behind it
                return 200, '<script src="/assets/index~concurrent99.js"></script>'
            if parsed.path == "/assets/index~concurrent99.js":
                with lock:
                    js_fetches += 1
                return 200, f'window.__tok="{VALID_FRESH_JWT}";'
            return 404, None

        auth = req.headers.get("Authorization", "")
        if auth == f"Bearer {VALID_OLD_JWT}":
            barrier.wait()  # Synchronize all 5 workers hitting 401 at the same instant
            return 401, None
        if auth == f"Bearer {VALID_FRESH_JWT}":
            return 200, {
                "results": {
                    "songs": {
                        "data": [
                            {
                                "id": "999",
                                "attributes": {"name": "Song", "artistName": "Artist", "durationInMillis": 200000},
                            }
                        ]
                    }
                }
            }
        return 401, None

    sess = _make_mock_session(handler)
    client = AppleMusicClient(storefront="tr", secret_store=store, session=sess)
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(client.search_songs, f"Song {i}") for i in range(5)]
            results = [f.result(timeout=5.0) for f in futures]

        assert all(len(r) == 1 and r[0].catalog_id == "999" for r in results)
        # Single-flight guarantee: exactly ONE HTML fetch and ONE JS bundle fetch across 5 threads!
        assert html_fetches == 1
        assert js_fetches == 1
        assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == VALID_FRESH_JWT
    finally:
        sess.close()


def test_expired_media_user_token_raises_specific_auth_error_after_bearer_retry() -> None:
    store = InMemorySecretStore(
        {
            ACCOUNT_APPLE_BEARER_TOKEN: VALID_OLD_JWT,
            ACCOUNT_APPLE_MEDIA_USER_TOKEN: "expired_user_tok",
        }
    )
    scrape_count = 0

    def handler(req: requests.PreparedRequest) -> tuple[int, dict[str, Any] | str | None]:
        nonlocal scrape_count
        parsed = urlparse(req.url or "")
        if parsed.netloc == "music.apple.com":
            if parsed.path in ("", "/"):
                scrape_count += 1
                return 200, '<script src="/assets/index~fresh.js"></script>'
            if parsed.path == "/assets/index~fresh.js":
                return 200, f'const jwt="{VALID_FRESH_JWT}";'
        # Both old and fresh Bearer fail because media-user-token itself is expired
        return 401, None

    now = [1000.0]
    sess = _make_mock_session(handler)
    client = AppleMusicClient(
        storefront="tr",
        secret_store=store,
        session=sess,
        refresh_cooldown_seconds=60.0,
        clock=lambda: now[0],
    )
    try:
        with pytest.raises(AuthError) as exc_info:
            client.search_songs("test")
        assert exc_info.value.service == "apple_music"
        assert exc_info.value.status_code == 401
        assert "media-user-token" in exc_info.value.message.lower()
        assert "apyt-music-setup" in exc_info.value.message.lower()
        assert scrape_count == 1

        # Second call within 60s cooldown does NOT scrape again
        now[0] += 10.0
        with pytest.raises(AuthError) as exc_info2:
            client.search_songs("test2")
        assert "media-user-token" in exc_info2.value.message.lower()
        assert scrape_count == 1
    finally:
        sess.close()


def test_apple_client_raises_auth_error_on_403() -> None:
    sess = _make_mock_session(lambda _req: (403, None))
    client = AppleMusicClient(VALID_OLD_JWT, "tok", session=sess)
    try:
        with pytest.raises(AuthError) as exc_info:
            client.search_songs("test")
        assert exc_info.value.service == "apple_music"
        assert exc_info.value.status_code == 403
        assert "media-user-token" in exc_info.value.message.lower()
    finally:
        sess.close()


def test_corrupted_jwt_in_js_bundle_rejected_cleanly() -> None:
    assert is_valid_apple_jwt(VALID_FRESH_JWT) is True
    assert is_valid_apple_jwt("eyJhbGciOiJNOTBASE64!!!.notjson.sig") is False
    # Valid base64 header, but payload missing both exp and iss
    missing_claims = _make_fake_jwt({"alg": "ES256"}, {"foo": "bar"})
    assert is_valid_apple_jwt(missing_claims) is False

    def handler(req: requests.PreparedRequest) -> tuple[int, dict[str, Any] | str | None]:
        parsed = urlparse(req.url or "")
        if parsed.path in ("", "/"):
            return 200, '<script src="/assets/index~bad.js"></script>'
        if parsed.path == "/assets/index~bad.js":
            return 200, f'const fake1="eyJhbGciOiJbad.invalid_json.sig"; const fake2="{missing_claims}";'
        return 404, None

    sess = _make_mock_session(handler)
    try:
        with pytest.raises(BearerRefreshError):
            fetch_public_apple_bearer_token(sess)
    finally:
        sess.close()


def test_ytm_client_search_radio_and_auth_error() -> None:
    class StubYTM:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def search(self, query: str, filter: str = "songs", limit: int = 8) -> list[dict[str, Any]]:
            if self.fail:
                raise RuntimeError("Server returned HTTP 401: Unauthorized")
            return [
                {
                    "videoId": "karaoke_1",
                    "title": "Digital Love (Karaoke)",
                    "artists": [{"name": "Karaoke Stars"}],
                    "duration_seconds": 300,
                },
                {
                    "videoId": "orig_1",
                    "title": "Digital Love",
                    "artists": [{"name": "Daft Punk"}],
                    "album": {"name": "Discovery"},
                    "duration_seconds": 301,
                },
            ]

        def get_watch_playlist(self, videoId: str, radio: bool = True, limit: int = 25) -> dict[str, Any]:
            assert radio is True
            assert videoId == "orig_1"
            return {
                "tracks": [
                    {"videoId": "orig_1", "title": "Digital Love", "artists": [{"name": "Daft Punk"}], "length": "5:01"},
                    {"videoId": "rec_1", "title": "Voyager", "artists": [{"name": "Daft Punk"}], "length": "3:47"},
                    {"videoId": "rec_1", "title": "Voyager", "artists": [{"name": "Daft Punk"}], "length": "3:47"},
                ]
            }

    ytm = YTMClient(ytm=StubYTM())  # type: ignore[arg-type]
    found = ytm.search_song(TrackInfo("Digital Love", "Daft Punk", duration_ms=301_000, player_state="Playing"))
    assert found is not None
    assert found.video_id == "orig_1"

    radio = ytm.get_radio_tracks("orig_1", limit=25)
    assert [t.video_id for t in radio] == ["orig_1", "rec_1"]
    assert radio[1].duration_ms == 227_000
    ytm.close()

    failing = YTMClient(ytm=StubYTM(fail=True))  # type: ignore[arg-type]
    with pytest.raises(AuthError) as exc_info:
        failing.search_song(TrackInfo("Digital Love", "Daft Punk", player_state="Playing"))
    assert exc_info.value.service == "ytm"
    assert exc_info.value.status_code == 401
    failing.close()


def test_ytm_chained_radio_15_vs_40_dedup_and_order() -> None:
    calls: list[tuple[str, int]] = []

    batch1 = [
        {"videoId": f"b1_{i}", "title": f"Song {i}", "artists": [{"name": f"Artist {i}"}], "length": "3:20"}
        for i in range(25)
    ]
    batch2 = [
        {"videoId": "b1_24", "title": "Song 24", "artists": [{"name": "Artist 24"}], "length": "3:20"},
        {"videoId": "b2_dup_key", "title": "Song 5 (Remastered 2020)", "artists": [{"name": "Artist 5 - Topic"}], "length": "3:21"},
    ] + [
        {"videoId": f"b2_{i}", "title": f"Chained Song {i}", "artists": [{"name": f"ChainArtist {i}"}], "length": "3:30"}
        for i in range(23)
    ]

    class ChainedStubYTM:
        def get_watch_playlist(self, videoId: str, radio: bool = True, limit: int = 25) -> dict[str, Any]:
            assert radio is True
            calls.append((videoId, limit))
            if videoId == "b1_0":
                return {"tracks": batch1}
            if videoId == "b1_24":
                return {"tracks": batch2}
            return {"tracks": []}

    ytm = YTMClient(ytm=ChainedStubYTM())  # type: ignore[arg-type]
    seed = YTMTrack("b1_0", "Song 0", "Artist 0", duration_ms=200_000)

    res15 = ytm.get_chained_radio_tracks("b1_0", target_size=15, seed_track=seed)
    assert calls == [("b1_0", 25)]
    assert res15[0].video_id == "b1_0"
    assert len(res15) == 25

    calls.clear()
    res40 = ytm.get_chained_radio_tracks("b1_0", target_size=40, seed_track=seed)
    assert calls == [("b1_0", 25), ("b1_24", 25)]
    assert res40[0].video_id == "b1_0"
    assert len(res40) == 48
    assert "b2_dup_key" not in [t.video_id for t in res40]
    assert [t.video_id for t in res40[:25]] == [f"b1_{i}" for i in range(25)]
    assert [t.video_id for t in res40[25:]] == [f"b2_{i}" for i in range(23)]
    ytm.close()


def test_ytm_report_listen_dual_playback_and_watchtime_signals_and_rating() -> None:
    from urllib.parse import parse_qs, urlsplit

    sent_urls: list[str] = []
    rated_calls: list[tuple[str, str]] = []

    class FakeResp:
        def __init__(self, code: int = 204) -> None:
            self.status_code = code

    class TelemetryStubYTM:
        def __init__(self, status_code: int = 204) -> None:
            self.status_code = status_code
            self.checked_auth = False

        def _check_auth(self) -> None:
            self.checked_auth = True

        def get_song(self, videoId: str) -> dict[str, Any]:
            return {
                "playbackTracking": {
                    "videostatsPlaybackUrl": {
                        "baseUrl": f"https://s.youtube.com/api/stats/playback?cl=999&docid={videoId}&ei=ABC"
                    },
                    "videostatsWatchtimeUrl": {
                        "baseUrl": f"https://s.youtube.com/api/stats/watchtime?cl=999&docid={videoId}&ei=ABC"
                    },
                }
            }

        def _send_get_request(self, url: str) -> FakeResp:
            sent_urls.append(url)
            return FakeResp(self.status_code)

        def rate_song(self, videoId: str, rating: str) -> dict[str, Any]:
            rated_calls.append((videoId, rating))
            return {"status": "ok"}

    stub = TelemetryStubYTM(status_code=204)
    ytm = YTMClient(ytm=stub)  # type: ignore[arg-type]
    cpn = ytm.report_listen("vid_daft_1", listened_sec=184.5, duration_sec=240.0)

    assert stub.checked_auth is True
    assert len(cpn) == 16
    assert len(sent_urls) == 2

    pb_split = urlsplit(sent_urls[0])
    wt_split = urlsplit(sent_urls[1])
    pb_qs = parse_qs(pb_split.query)
    wt_qs = parse_qs(wt_split.query)

    # Existing baseUrl params preserved & identical 16-char cpn used on both signals!
    assert pb_split.path == "/api/stats/playback"
    assert pb_qs["docid"] == ["vid_daft_1"]
    assert pb_qs["cl"] == ["999"]
    assert pb_qs["cpn"] == [cpn]
    assert pb_qs["c"] == ["WEB_REMIX"]

    assert wt_split.path == "/api/stats/watchtime"
    assert wt_qs["docid"] == ["vid_daft_1"]
    assert wt_qs["cpn"] == [cpn]
    assert wt_qs["st"] == ["0"]
    assert wt_qs["et"] == ["184.5"]
    assert wt_qs["cmt"] == ["184.5"]
    assert wt_qs["rt"] == ["184.5"]
    assert wt_qs["len"] == ["240"]
    assert wt_qs["final"] == ["1"]
    assert wt_qs["state"] == ["paused"]
    assert wt_qs["ns"] == ["yt"]

    ytm.rate_song("vid_daft_1", "LIKE")
    ytm.rate_song("vid_daft_1", "DISLIKE")
    assert rated_calls == [("vid_daft_1", "LIKE"), ("vid_daft_1", "DISLIKE")]
    ytm.close()

    # 401/403 on stats endpoint raises AuthError
    unauth_ytm = YTMClient(ytm=TelemetryStubYTM(status_code=401))  # type: ignore[arg-type]
    with pytest.raises(AuthError) as exc_info:
        unauth_ytm.report_listen("vid_daft_1", listened_sec=60.0, duration_sec=180.0)
    assert exc_info.value.service == "ytm"
    assert exc_info.value.status_code == 401
    unauth_ytm.close()


def test_apple_client_rate_song_with_bearer_auto_refresh() -> None:
    store = InMemorySecretStore(
        {
            ACCOUNT_APPLE_BEARER_TOKEN: VALID_OLD_JWT,
            ACCOUNT_APPLE_MEDIA_USER_TOKEN: "valid_user_tok",
        }
    )
    rating_bodies: list[dict[str, Any]] = []

    def handler(req: requests.PreparedRequest) -> tuple[int, dict[str, Any] | str | None]:
        parsed = urlparse(req.url or "")
        if parsed.netloc == "music.apple.com":
            if parsed.path in ("", "/"):
                return 200, '<script src="/assets/index~rate.js"></script>'
            if parsed.path == "/assets/index~rate.js":
                return 200, f'const jwt="{VALID_FRESH_JWT}";'
            return 404, None

        if req.method == "PUT" and parsed.path == "/v1/me/ratings/songs/1440857781":
            if req.headers.get("Authorization") == f"Bearer {VALID_OLD_JWT}":
                return 401, None
            body = json.loads((req.body or b"").decode() if isinstance(req.body, bytes) else str(req.body))
            rating_bodies.append(body)
            return 200, {"data": [{"id": "1440857781", "type": "ratings"}]}
        return 404, None

    sess = _make_mock_session(handler)
    client = AppleMusicClient(storefront="tr", secret_store=store, session=sess)
    try:
        client.rate_song("1440857781", 1)
        assert rating_bodies == [{"type": "rating", "attributes": {"value": 1}}]
        assert store.get(ACCOUNT_APPLE_BEARER_TOKEN) == VALID_FRESH_JWT
    finally:
        sess.close()

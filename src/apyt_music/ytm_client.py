"""YouTube Music API client wrapper with in-memory Keychain auth and lazy pooled sessions."""

from __future__ import annotations

import json
import logging
import secrets
from typing import TYPE_CHECKING, Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from apyt_music.keychain import ACCOUNT_YTM_BROWSER_AUTH, SecretStore
from apyt_music.matcher import make_normalized_key, parse_duration_to_ms, select_best_ytm_match
from apyt_music.models import AuthError, TrackInfo, YTMTrack

if TYPE_CHECKING:
    import requests
    from ytmusicapi import YTMusic

logger = logging.getLogger(__name__)

_CPN_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
_VALID_RATINGS = frozenset({"LIKE", "DISLIKE", "INDIFFERENT"})


def generate_cpn() -> str:
    """Generate a standard 16-character URL-safe YouTube Client Playback Nonce (cpn)."""
    return "".join(secrets.choice(_CPN_ALPHABET) for _ in range(16))


def _format_seconds(value: float) -> str:
    """Format playback seconds cleanly (e.g. '184.25' or '180')."""
    clamped = max(0.0, float(value))
    formatted = f"{clamped:.3f}".rstrip("0").rstrip(".")
    return formatted or "0"


def _merge_tracking_url(base_url: str, extra_params: Mapping[str, str]) -> str:
    """Append/override tracking query parameters while keeping all existing baseUrl params intact."""
    parts = urlsplit(base_url)
    existing = parse_qsl(parts.query, keep_blank_values=True)
    override_keys = set(extra_params.keys())
    merged: list[tuple[str, str]] = [(k, v) for k, v in existing if k not in override_keys]
    for k, v in extra_params.items():
        merged.append((k, str(v)))
    new_query = urlencode(merged)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _create_pooled_session() -> requests.Session:
    import requests as req_lib
    from requests.adapters import HTTPAdapter

    session = req_lib.Session()
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _check_ytm_auth_error(exc: Exception) -> None:
    """Translate HTTP 401/403 or ytmusicapi auth errors into AuthError."""
    if isinstance(exc, AuthError):
        raise exc

    status_code: int | None = None
    resp = getattr(exc, "response", None)
    if resp is not None:
        status_code = getattr(resp, "status_code", None)

    msg = str(exc)
    lower = msg.lower()
    if status_code in (401, 403) or any(
        token in lower
        for token in (
            "http 401",
            "http 403",
            "401:",
            "403:",
            "status code 401",
            "status code 403",
            "unauthorized",
            "sign in to confirm",
            "please sign in",
            "authentication",
        )
    ):
        raise AuthError(
            "ytm",
            "YouTube Music session expired or unauthorized. Run apyt-music-setup to refresh credentials.",
            status_code=status_code or (401 if "401" in lower else 403 if "403" in lower else None),
        ) from exc


def _parse_ytm_track(item: dict[str, Any]) -> YTMTrack | None:
    video_id = item.get("videoId")
    title = item.get("title")
    if not video_id or not title:
        return None

    artists_raw = item.get("artists") or []
    if isinstance(artists_raw, list):
        artist_names = [a.get("name", "").strip() for a in artists_raw if isinstance(a, dict) and a.get("name")]
        artist = ", ".join(artist_names)
    else:
        artist = str(artists_raw)

    album_raw = item.get("album")
    album = album_raw.get("name", "") if isinstance(album_raw, dict) else (str(album_raw) if album_raw else "")

    duration_ms = 0
    if item.get("duration_seconds") is not None:
        duration_ms = parse_duration_to_ms(item["duration_seconds"])
    elif item.get("length"):
        duration_ms = parse_duration_to_ms(item["length"])
    elif item.get("duration"):
        duration_ms = parse_duration_to_ms(item["duration"])

    return YTMTrack(
        video_id=str(video_id),
        title=str(title),
        artist=artist,
        album=album,
        duration_ms=duration_ms,
    )


class YTMClient:
    """Persistent, low-overhead wrapper over ytmusicapi.YTMusic using in-memory Keychain auth."""

    def __init__(
        self,
        secret_store: SecretStore | None = None,
        *,
        ytm: YTMusic | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._session = session
        self._owns_session = session is None
        self._ytm = ytm

    def reload_credentials(self) -> None:
        """Clear cached YTMusic instance so updated Keychain auth is reloaded on next call."""
        self._ytm = None

    def _ensure_client(self) -> YTMusic:
        if self._ytm is not None:
            return self._ytm

        raw_auth = (
            self._secret_store.get(ACCOUNT_YTM_BROWSER_AUTH)
            if self._secret_store is not None
            else None
        )
        if not raw_auth or not raw_auth.strip():
            raise AuthError(
                "ytm",
                "YouTube Music credentials not found in macOS Keychain. Run apyt-music-setup.",
                status_code=401,
            )

        try:
            auth_dict = json.loads(raw_auth)
            if not isinstance(auth_dict, dict):
                raise ValueError("Expected JSON object for ytm_browser_auth")
        except Exception as exc:
            raise AuthError(
                "ytm",
                f"Stored YouTube Music credentials are malformed: {exc}",
                status_code=401,
            ) from exc

        from ytmusicapi import YTMusic as YTMusicCls

        if self._session is None:
            self._session = _create_pooled_session()

        try:
            # Pass parsed dict strictly in memory — zero plaintext files written to disk.
            self._ytm = YTMusicCls(
                auth=auth_dict,
                requests_session=self._session,
            )
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise AuthError("ytm", f"Failed to initialize YTMusic auth: {exc}", status_code=401) from exc
        return self._ytm

    def close(self) -> None:
        if self._owns_session and self._session is not None:
            self._session.close()
            self._session = None

    def search_song(self, track: TrackInfo, limit: int = 8) -> YTMTrack | None:
        """Search YouTube Music for a song and return the best scored match."""
        ytm = self._ensure_client()
        query = f"{track.artist} {track.name}".strip()
        try:
            results = ytm.search(query, filter="songs", limit=limit)
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise

        candidates = [parsed for item in (results or []) if (parsed := _parse_ytm_track(item)) is not None]
        if not candidates:
            logger.info("YTM search returned no song candidates for query=%r", query)
            return None

        best = select_best_ytm_match(track, candidates)
        if best is None:
            logger.info("No YTM candidate exceeded match threshold for %r - %r", track.artist, track.name)
            return None

        logger.debug("Resolved YTM videoId=%s for %r - %r", best.video_id, track.artist, track.name)
        return best

    def get_radio_tracks(self, video_id: str, limit: int = 25) -> list[YTMTrack]:
        """Fetch personalized radio recommendations via get_watch_playlist."""
        ytm = self._ensure_client()
        try:
            playlist = ytm.get_watch_playlist(videoId=video_id, radio=True, limit=limit)
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise

        raw_tracks = playlist.get("tracks") if isinstance(playlist, dict) else []
        tracks: list[YTMTrack] = []
        seen_ids: set[str] = set()
        for item in raw_tracks or []:
            parsed = _parse_ytm_track(item)
            if parsed is None or parsed.video_id in seen_ids:
                continue
            seen_ids.add(parsed.video_id)
            tracks.append(parsed)
        return tracks

    def get_chained_radio_tracks(
        self,
        seed_video_id: str,
        *,
        target_size: int = 40,
        seed_track: YTMTrack | None = None,
    ) -> list[YTMTrack]:
        """Fetch personalized radio tracks with optional two-step chaining for 40-track sessions."""
        tracks: list[YTMTrack] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()

        def _add(item: YTMTrack) -> None:
            norm_key = make_normalized_key(item.title, item.artist)
            if item.video_id in seen_ids or (norm_key and norm_key in seen_keys):
                return
            seen_ids.add(item.video_id)
            if norm_key:
                seen_keys.add(norm_key)
            tracks.append(item)

        if seed_track is not None:
            _add(seed_track)

        first_batch = self.get_radio_tracks(seed_video_id, limit=25)
        for item in first_batch:
            _add(item)

        if target_size <= 15 or not tracks:
            return tracks[:25]

        chain_seed_vid = tracks[-1].video_id
        if chain_seed_vid == seed_video_id and len(tracks) > 1:
            chain_seed_vid = tracks[-2].video_id

        if chain_seed_vid and chain_seed_vid != seed_video_id:
            second_batch = self.get_radio_tracks(chain_seed_vid, limit=25)
            for item in second_batch:
                _add(item)

        buffer_cap = max(target_size + 8, 48)
        return tracks[:buffer_cap]

    def report_listen(
        self,
        video_id: str,
        listened_sec: float,
        duration_sec: float,
        *,
        cpn: str | None = None,
    ) -> str:
        """Report a qualifying listen via authenticated stats/playback + stats/watchtime signals.

        Uses a single shared 16-character `cpn` across both endpoints so YouTube Music updates
        both recommendation history / On Repeat AND total watchtime / Recap minutes.
        Returns the `cpn` used.
        """
        ytm = self._ensure_client()

        # Guard against unauthenticated YTMusic instances which silently return 204 without recording history.
        check_auth = getattr(ytm, "_check_auth", None)
        if callable(check_auth):
            try:
                check_auth()
            except Exception as exc:
                _check_ytm_auth_error(exc)
                raise AuthError(
                    "ytm",
                    f"YouTube Music session is not authenticated: {exc}",
                    status_code=401,
                ) from exc

        try:
            song = ytm.get_song(video_id)
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise

        tracking = (song.get("playbackTracking") if isinstance(song, dict) else None) or {}
        playback_base = str((tracking.get("videostatsPlaybackUrl") or {}).get("baseUrl") or "").strip()
        watchtime_base = str((tracking.get("videostatsWatchtimeUrl") or {}).get("baseUrl") or "").strip()
        if not playback_base or not watchtime_base:
            raise RuntimeError(f"Missing playbackTracking URLs in get_song response for videoId={video_id!r}")

        nonce = cpn if (cpn and len(cpn) == 16) else generate_cpn()
        net_val = max(0.0, float(listened_sec))
        dur_val = max(net_val, float(duration_sec)) if duration_sec > 0 else net_val
        if dur_val > 0:
            net_val = min(net_val, dur_val)

        fmt_net = _format_seconds(net_val)
        fmt_dur = _format_seconds(dur_val)

        # 1. Playback signal (stats/playback) -> populates YTM history, On Repeat & radio personalization
        playback_url = _merge_tracking_url(
            playback_base,
            {
                "ver": "2",
                "c": "WEB_REMIX",
                "cpn": nonce,
            },
        )
        pb_resp = self._send_authenticated_get(ytm, playback_url)
        self._verify_tracking_response(pb_resp, "stats/playback")

        # 2. Watchtime signal (stats/watchtime) -> registers actual listened minutes with identical cpn
        watchtime_url = _merge_tracking_url(
            watchtime_base,
            {
                "ver": "2",
                "ns": "yt",
                "c": "WEB_REMIX",
                "cpn": nonce,
                "st": "0",
                "et": fmt_net,
                "cmt": fmt_net,
                "len": fmt_dur,
                "state": "paused",
                "final": "1",
                "rt": fmt_net,
                "el": "detailpage",
                "hl": "en",
            },
        )
        wt_resp = self._send_authenticated_get(ytm, watchtime_url)
        self._verify_tracking_response(wt_resp, "stats/watchtime")

        logger.info(
            "Synced YTM playback + watchtime for videoId=%s (listened=%ss/%ss, cpn=%s)",
            video_id,
            fmt_net,
            fmt_dur,
            nonce,
        )
        return nonce

    def _send_authenticated_get(self, ytm: Any, url: str) -> Any:
        send_get = getattr(ytm, "_send_get_request", None)
        if not callable(send_get):
            raise RuntimeError("YTMusic instance does not expose authenticated _send_get_request")
        try:
            return send_get(url)
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise

    @staticmethod
    def _verify_tracking_response(resp: Any, label: str) -> None:
        status = int(getattr(resp, "status_code", 0) or 0)
        if status in (401, 403):
            raise AuthError(
                "ytm",
                f"YouTube Music {label} rejected credentials (HTTP {status}). Run apyt-music-setup.",
                status_code=status,
            )
        if not (200 <= status < 300):
            raise RuntimeError(f"YouTube Music {label} failed with HTTP {status}")

    def rate_song(self, video_id: str, rating: str = "LIKE") -> None:
        """Rate a song on YouTube Music ('LIKE', 'DISLIKE', or 'INDIFFERENT')."""
        norm_rating = rating.strip().upper()
        if norm_rating not in _VALID_RATINGS:
            raise ValueError(f"Invalid rating {rating!r}; expected one of {sorted(_VALID_RATINGS)}")
        ytm = self._ensure_client()
        try:
            ytm.rate_song(video_id, norm_rating)
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise

    def validate_auth(self) -> bool:
        """Verify that stored Keychain credentials authenticate cleanly."""
        ytm = self._ensure_client()
        try:
            if hasattr(ytm, "get_account_info"):
                info = ytm.get_account_info()
                return isinstance(info, dict) and bool(info)
            res = ytm.get_library_songs(limit=1)
            return isinstance(res, list)
        except Exception as exc:
            _check_ytm_auth_error(exc)
            raise

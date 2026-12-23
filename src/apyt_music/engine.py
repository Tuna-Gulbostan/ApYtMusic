"""Core event-driven engine for ApYtMusic (Phases 1–3).

Features:
- Event-driven com.apple.Music.playerInfo track state tracking (zero polling).
- Explicit user-triggered radio sessions (Start Radio / Refresh / Hotkey).
- Two-way YouTube Music listening telemetry (playback + watchtime) & offline retry queue.
- One-click Dual Like (YTM + Apple Music) and Permanent Blacklist / Dislike & Skip.
- Optional Anti-Repetition Cooldown (default strictly OFF = 0 days; 2 or 5 days optional).
- Configurable 15 or 40 track sessions with two-step YTM radio chaining.
- Parallel Apple Music catalog matching (max_workers=5) with strict YTM index ordering.
- Zero-idle-cost `menuWillOpen_` pre-warming, optional Hot-Standby, and Smart Resume.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import Any, Callable, Mapping

from apyt_music.apple_music_client import AppleMusicClient
from apyt_music.applescript import MusicController
from apyt_music.cache import TrackCache
from apyt_music.config import (
    AppConfig,
    normalize_cooldown_days,
    normalize_playlist_size,
    save_config,
)
from apyt_music.debounce import Debouncer
from apyt_music.keychain import SecretStore
from apyt_music.matcher import (
    make_normalized_key,
    normalize_title,
    score_candidate,
    select_best_apple_match,
)
from apyt_music.models import (
    VALID_COOLDOWN_DAYS,
    VALID_PLAYLIST_SIZES,
    AppStatus,
    AppleTrack,
    AuthError,
    BlacklistEntry,
    RadioMatchStats,
    RadioQueueEntry,
    ResumeMode,
    TrackInfo,
    YTMTrack,
)
from apyt_music.notifier import send_notification
from apyt_music.scrobbler import ListeningScrobbler
from apyt_music.ytm_client import YTMClient

logger = logging.getLogger(__name__)

_PrewarmKey = tuple[str, int, int]  # (normalized_track_key, playlist_size, cooldown_days)


def parse_player_info(user_info: Mapping[str, Any]) -> TrackInfo | None:
    """Parse com.apple.Music.playerInfo userInfo dictionary into TrackInfo."""
    if not user_info:
        return None

    state = str(user_info.get("Player State") or "").strip()
    name = str(user_info.get("Name") or "").strip()
    artist = str(user_info.get("Artist") or "").strip()
    album = str(user_info.get("Album") or "").strip()

    raw_total = user_info.get("Total Time")
    duration_ms = 0
    if raw_total is not None:
        try:
            duration_ms = int(float(raw_total))
        except (TypeError, ValueError):
            duration_ms = 0

    if not name and not state:
        return None

    return TrackInfo(
        name=name,
        artist=artist,
        album=album,
        duration_ms=duration_ms,
        player_state=state,
    )


class RadioEngine:
    """Thread-safe, event-driven orchestrator for YTM Live Radio and two-way YTM training."""

    def __init__(
        self,
        config: AppConfig,
        cache: TrackCache,
        ytm: YTMClient,
        apple: AppleMusicClient,
        music: MusicController | None = None,
        *,
        secret_store: SecretStore | None = None,
        scrobbler: ListeningScrobbler | None = None,
        standby_debouncer: Debouncer | None = None,
        executor: ThreadPoolExecutor | None = None,
        match_executor: ThreadPoolExecutor | None = None,
        notify_fn: Callable[[str, str, str], bool] = send_notification,
        on_status_change: Callable[[AppStatus, str], None] | None = None,
        on_auth_error: Callable[[AuthError], None] | None = None,
        on_track_change: Callable[[TrackInfo], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self._cache = cache
        self._ytm = ytm
        self._apple = apple
        self._music = music or MusicController()
        self._secret_store = secret_store
        self._standby_debouncer = standby_debouncer or Debouncer(
            delay_seconds=config.hot_standby_delay_seconds
        )
        self._executor = executor or ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="apyt-worker",
        )
        self._owns_executor = executor is None
        self._match_executor = match_executor
        self._owns_match_executor = match_executor is None
        self._notify_fn = notify_fn
        self._on_status_change = on_status_change
        self._on_auth_error = on_auth_error
        self._on_track_change = on_track_change
        self._status_listeners: list[Callable[[AppStatus, str], None]] = []
        self._track_listeners: list[Callable[[TrackInfo], None]] = []
        if on_status_change is not None:
            self._status_listeners.append(on_status_change)
        if on_track_change is not None:
            self._track_listeners.append(on_track_change)
        self._clock = clock
        self._wall_clock = wall_clock
        self._dry_run = dry_run

        self._lock = threading.RLock()
        self._status: AppStatus = AppStatus.IDLE
        self._status_detail: str = ""
        self._paused: bool = False
        self._paused_by_auth_error: bool = False
        self._auth_error_service: str = ""
        self._auth_error_message: str = ""
        self._last_track: TrackInfo | None = None
        self._last_playing_identity: tuple[str, str, str, int] | None = None

        self._active_queue: list[RadioQueueEntry] = self._cache.load_radio_queue()
        self._playlist_id: str | None = self._cache.get_meta("playlist_id")
        self._last_match_stats: RadioMatchStats | None = None
        self._job_seq: int = 0

        # In-memory menuWillOpen_ pre-warm state (never writes to Apple Music)
        self._prewarm_key: _PrewarmKey | None = None
        self._prewarm_future: Future[tuple[list[AppleTrack], RadioMatchStats]] | None = None
        self._prewarm_result: tuple[list[AppleTrack], RadioMatchStats] | None = None
        self._prewarm_timestamp: float = 0.0

        # Optional Hot-Standby ready marker (playlist already written to Apple Music)
        self._hot_standby_key: _PrewarmKey | None = None

        self._scrobbler = scrobbler or ListeningScrobbler(
            cache=self._cache,
            ytm=self._ytm,
            executor=self._executor,
            is_enabled_fn=lambda: self.scrobble_enabled,
            is_paused_fn=lambda: self.paused or self.status == AppStatus.AUTH_ERROR,
            storefront_fn=lambda: self.config.storefront,
            radio_queue_lookup=self._lookup_queue_video_id,
            on_auth_error=self._handle_auth_error,
            monotonic_clock=self._clock,
            wall_clock=self._wall_clock,
            dry_run=self._dry_run,
        )

    # ------------------------------------------------------------------
    # Properties & Controls (safe to call from Menu Bar UI thread)
    # ------------------------------------------------------------------

    @property
    def status(self) -> AppStatus:
        with self._lock:
            return self._status

    @property
    def status_detail(self) -> str:
        with self._lock:
            return self._status_detail

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def playlist_size(self) -> int:
        with self._lock:
            return self.config.playlist_size

    @property
    def resume_mode(self) -> ResumeMode:
        with self._lock:
            return self.config.resume_mode

    @property
    def hot_standby_enabled(self) -> bool:
        with self._lock:
            return self.config.hot_standby_enabled

    @property
    def scrobble_enabled(self) -> bool:
        with self._lock:
            return self.config.scrobble_enabled

    @property
    def cooldown_days(self) -> int:
        with self._lock:
            return self.config.cooldown_days

    @property
    def active_queue(self) -> list[RadioQueueEntry]:
        with self._lock:
            return list(self._active_queue)

    @property
    def last_track(self) -> TrackInfo | None:
        with self._lock:
            return self._last_track

    @property
    def last_match_stats(self) -> RadioMatchStats | None:
        with self._lock:
            return self._last_match_stats

    @property
    def scrobbler(self) -> ListeningScrobbler:
        return self._scrobbler

    @property
    def secret_store(self) -> SecretStore | None:
        return self._secret_store

    @property
    def auth_error_service(self) -> str:
        with self._lock:
            return self._auth_error_service

    @property
    def auth_error_message(self) -> str:
        with self._lock:
            return self._auth_error_message

    def add_status_listener(self, listener: Callable[[AppStatus, str], None]) -> None:
        with self._lock:
            if listener not in self._status_listeners:
                self._status_listeners.append(listener)

    def add_track_listener(self, listener: Callable[[TrackInfo], None]) -> None:
        with self._lock:
            if listener not in self._track_listeners:
                self._track_listeners.append(listener)

    def reload_credentials(self) -> None:
        """Reload credentials from SecretStore on both YTM and Apple Music clients."""
        reload_ytm = getattr(self._ytm, "reload_credentials", None)
        if callable(reload_ytm):
            reload_ytm()
        reload_apple = getattr(self._apple, "reload_credentials", None)
        if callable(reload_apple):
            reload_apple()

    def recover_from_auth_error(self, *, service: str = "") -> bool:
        """Clear AuthError state and auto-resume if the failing service was refreshed & verified."""
        self.reload_credentials()
        recovered = False
        with self._lock:
            self._invalidate_caches_locked()
            matches_service = (
                not service
                or not self._auth_error_service
                or self._auth_error_service == service
            )
            if self._status == AppStatus.AUTH_ERROR and matches_service:
                self._auth_error_service = ""
                self._auth_error_message = ""
                if self._paused_by_auth_error:
                    self._paused = False
                    self._paused_by_auth_error = False
                self._set_status_locked(
                    AppStatus.PAUSED if self._paused else AppStatus.IDLE,
                    "Paused by user" if self._paused else "",
                )
                recovered = True
        if recovered:
            logger.info("Recovered from AuthError (service=%s) and resumed engine.", service or "all")
            self._scrobbler.trigger_pending_flush()
        return recovered

    def list_blacklist(self) -> list[BlacklistEntry]:
        return self._cache.list_blacklist()

    def remove_blacklist_entry(self, entry_id: int) -> bool:
        removed = self._cache.remove_blacklist(entry_id)
        if removed:
            with self._lock:
                self._invalidate_caches_locked()
        return removed

    def clear_blacklist(self) -> int:
        count = self._cache.clear_blacklist()
        if count > 0:
            with self._lock:
                self._invalidate_caches_locked()
        return count

    def set_playlist_size(self, size: int, persist: bool = True) -> None:
        if size not in VALID_PLAYLIST_SIZES:
            raise ValueError(f"playlist_size must be one of {VALID_PLAYLIST_SIZES}, got {size}")
        with self._lock:
            if self.config.playlist_size == size:
                return
            self.config.playlist_size = normalize_playlist_size(size)
            self._invalidate_caches_locked()
        logger.info("Updated playlist_size to %d tracks", size)
        self._persist_config_if_needed(persist)

    def set_resume_mode(self, mode: ResumeMode, persist: bool = True) -> None:
        with self._lock:
            self.config.resume_mode = mode
        logger.info("Updated resume_mode to %s", mode.value)
        self._persist_config_if_needed(persist)

    def set_cooldown_days(self, days: int, persist: bool = True) -> None:
        if days not in VALID_COOLDOWN_DAYS:
            raise ValueError(f"cooldown_days must be one of {VALID_COOLDOWN_DAYS}, got {days}")
        with self._lock:
            if self.config.cooldown_days == days:
                return
            self.config.cooldown_days = normalize_cooldown_days(days)
            self._invalidate_caches_locked()
        logger.info("Updated anti-repetition cooldown_days to %d", days)
        self._persist_config_if_needed(persist)

    def set_scrobble_enabled(self, enabled: bool, persist: bool = True) -> None:
        with self._lock:
            self.config.scrobble_enabled = bool(enabled)
        logger.info("YTM History & Watchtime Sync %s", "enabled" if enabled else "disabled")
        self._persist_config_if_needed(persist)
        if enabled:
            self._scrobbler.trigger_pending_flush()

    def toggle_scrobble_enabled(self) -> bool:
        new_val = not self.scrobble_enabled
        self.set_scrobble_enabled(new_val)
        return new_val

    def set_hot_standby(self, enabled: bool, persist: bool = True) -> None:
        with self._lock:
            self.config.hot_standby_enabled = bool(enabled)
            if not enabled:
                self._standby_debouncer.cancel()
                self._hot_standby_key = None
                if self._status == AppStatus.READY_STANDBY:
                    self._set_status_locked(AppStatus.IDLE, "")
        logger.info("Hot-Standby preload %s", "enabled" if enabled else "disabled")
        self._persist_config_if_needed(persist)

    def toggle_hot_standby(self) -> bool:
        new_val = not self.hot_standby_enabled
        self.set_hot_standby(new_val)
        return new_val

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            self._paused_by_auth_error = False
            if paused:
                self._standby_debouncer.cancel()
                self._invalidate_prewarm_locked()
                if self._status != AppStatus.AUTH_ERROR:
                    self._set_status_locked(AppStatus.PAUSED, "Paused by user")
            else:
                self._auth_error_service = ""
                self._auth_error_message = ""
                self._set_status_locked(AppStatus.IDLE, "")
        logger.info("Engine %s", "paused" if paused else "resumed")
        if not paused:
            self._scrobbler.trigger_pending_flush()

    def toggle_paused(self) -> bool:
        new_paused = not self.paused
        self.set_paused(new_paused)
        return new_paused

    def shutdown(self) -> None:
        """Finalize active scrobble session, cancel timers, and release worker & HTTP pools."""
        self._standby_debouncer.cancel()
        try:
            self._scrobbler.flush(wait=True)
        except Exception:
            logger.debug("Error flushing active scrobble session on shutdown", exc_info=True)
        if self._owns_executor:
            self._executor.shutdown(wait=False, cancel_futures=True)
        if self._owns_match_executor and self._match_executor is not None:
            self._match_executor.shutdown(wait=False, cancel_futures=True)
        self._ytm.close()
        self._apple.close()
        self._cache.close()

    # ------------------------------------------------------------------
    # Menu Bar Insight Summaries (read lazily on menuWillOpen_, zero polling)
    # ------------------------------------------------------------------

    def get_today_telemetry_summary(self) -> str:
        """Return compact daily telemetry summary line for the menu bar."""
        tracks_count, total_minutes, pending_count = self._cache.get_today_stats()
        if not self.scrobble_enabled:
            sync_label = "YTM Sync Off"
        elif pending_count > 0:
            sync_label = f"Pending: {pending_count}"
        else:
            sync_label = "YTM Sync ✓"
        return f"Today: {tracks_count} tracks • {total_minutes} min • {sync_label}"

    def get_last_radio_summary(self) -> str | None:
        """Return last radio match & cache hit summary line when available."""
        with self._lock:
            stats = self._last_match_stats
        return stats.format_summary() if stats is not None else None

    def get_up_next_preview(self, limit: int = 5) -> list[RadioQueueEntry]:
        """Return the upcoming `limit` tracks in the active radio queue."""
        if limit <= 0:
            return []
        with self._lock:
            queue = list(self._active_queue)
            current = self._last_track

        if not queue:
            return []

        if current is not None and current.is_valid:
            idx = self._find_queue_index(current)
            if idx is not None:
                return queue[idx + 1 : idx + 1 + limit]
        return queue[:limit]

    def trigger_pending_scrobble_flush(self) -> Future[int] | None:
        """Opportunistically flush due offline scrobbles on user interaction."""
        return self._scrobbler.trigger_pending_flush()

    def _persist_config_if_needed(self, persist: bool) -> None:
        if persist and not self._dry_run:
            try:
                save_config(self.config)
            except Exception as exc:
                logger.warning("Failed to persist config change: %s", exc)

    def _set_status_locked(self, status: AppStatus, detail: str = "") -> None:
        self._status = status
        self._status_detail = detail
        listeners = list(self._status_listeners)
        if self._on_status_change is not None and self._on_status_change not in listeners:
            listeners.append(self._on_status_change)
        for cb in listeners:
            try:
                cb(status, detail)
            except Exception:
                logger.exception("Error in status listener callback")

    def _set_status(self, status: AppStatus, detail: str = "") -> None:
        with self._lock:
            self._set_status_locked(status, detail)

    def _invalidate_prewarm_locked(self) -> None:
        self._prewarm_key = None
        self._prewarm_future = None
        self._prewarm_result = None
        self._prewarm_timestamp = 0.0

    def _invalidate_caches_locked(self) -> None:
        self._invalidate_prewarm_locked()
        self._hot_standby_key = None
        if self._status == AppStatus.READY_STANDBY:
            self._set_status_locked(AppStatus.IDLE, "")

    def _make_session_key(self, track: TrackInfo, size: int | None = None) -> _PrewarmKey:
        with self._lock:
            eff_size = size if size is not None else self.config.playlist_size
            eff_cooldown = self.config.cooldown_days
        return (make_normalized_key(track.name, track.artist), eff_size, eff_cooldown)

    def _ensure_match_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._match_executor is None:
                self._match_executor = ThreadPoolExecutor(
                    max_workers=5,
                    thread_name_prefix="apyt-match",
                )
            return self._match_executor

    def _lookup_queue_video_id(self, norm_key: str) -> str | None:
        with self._lock:
            for entry in self._active_queue:
                if entry.normalized_key == norm_key and entry.ytm_video_id:
                    return entry.ytm_video_id
        return None

    def _lookup_queue_catalog_id(self, norm_key: str) -> str | None:
        with self._lock:
            for entry in self._active_queue:
                if entry.normalized_key == norm_key and entry.apple_catalog_id:
                    return entry.apple_catalog_id
        return None

    # ------------------------------------------------------------------
    # Event-Driven Track Listener (Zero Polling, Never Auto-Starts Radio)
    # ------------------------------------------------------------------

    def handle_player_notification(self, user_info: Mapping[str, Any]) -> bool:
        """Record com.apple.Music.playerInfo state, feed scrobbler, and optionally arm Hot-Standby."""
        track = parse_player_info(user_info)
        if track is None:
            return False

        # Feed all playback state transitions (`Playing`, `Paused`, `Stopped`) to the scrobbler
        self._scrobbler.handle_playback_event(track)

        if not track.is_valid:
            if not track.is_playing:
                self._standby_debouncer.cancel()
            return False

        track_changed = False
        schedule_standby = False
        track_key = make_normalized_key(track.name, track.artist)

        with self._lock:
            self._last_track = track

            if not track.is_playing:
                self._standby_debouncer.cancel()
                return False

            identity = track.identity_tuple()
            if identity == self._last_playing_identity:
                return False
            self._last_playing_identity = identity
            track_changed = True

            # Invalidate stale pre-warm / standby entries for previous tracks
            if self._prewarm_key is not None and self._prewarm_key[0] != track_key:
                self._invalidate_prewarm_locked()
            if self._hot_standby_key is not None and self._hot_standby_key[0] != track_key:
                self._hot_standby_key = None
                if self._status == AppStatus.READY_STANDBY:
                    self._set_status_locked(AppStatus.IDLE, "")

            if self._paused or self._status == AppStatus.AUTH_ERROR:
                self._standby_debouncer.cancel()
            elif self.config.hot_standby_enabled:
                if self._find_queue_index(track) is None:
                    schedule_standby = True
                else:
                    self._standby_debouncer.cancel()
            else:
                self._standby_debouncer.cancel()

        logger.info("Tracked playback change: %s — %s (%dms)", track.artist, track.name, track.duration_ms)

        with self._lock:
            track_listeners = list(self._track_listeners)
            if self._on_track_change is not None and self._on_track_change not in track_listeners:
                track_listeners.append(self._on_track_change)

        for cb in track_listeners:
            try:
                cb(track)
            except Exception:
                logger.exception("Error in on_track_change hook")

        if schedule_standby:
            self._standby_debouncer.schedule(self._on_hot_standby_debounced, track)

        return track_changed

    # ------------------------------------------------------------------
    # One-Click Dual Like & Permanent Blacklist / Dislike & Skip
    # ------------------------------------------------------------------

    def like_current_track(self, track: TrackInfo | None = None) -> Future[tuple[bool, bool]]:
        """Like the currently playing track on both YouTube Music and Apple Music."""
        with self._lock:
            seed = track or self._last_track
        return self._executor.submit(self._run_like_job, seed)

    def _run_like_job(self, seed: TrackInfo | None) -> tuple[bool, bool]:
        if seed is None or not seed.is_valid:
            seed = self._music.get_current_track()
        if seed is None or not seed.is_valid:
            logger.info("Like ignored: no currently playing track found.")
            return False, False

        if self._dry_run:
            logger.info("[DRY-RUN] Would Like %s — %s on YTM & Apple Music", seed.artist, seed.name)
            return True, True

        ytm_ok = False
        apple_ok = False

        try:
            ytm_vid = self._scrobbler.resolve_ytm_video_id(seed)
            if ytm_vid:
                self._ytm.rate_song(ytm_vid, "LIKE")
                ytm_ok = True
        except AuthError as exc:
            self._handle_auth_error(exc)
            return False, False
        except Exception as exc:
            logger.warning("Failed liking %s — %s on YouTube Music: %s", seed.artist, seed.name, exc)

        try:
            apple_cid = self._resolve_apple_catalog_id(seed)
            if apple_cid:
                self._apple.rate_song(apple_cid, 1)
                apple_ok = True
        except AuthError as exc:
            self._handle_auth_error(exc)
            return ytm_ok, False
        except Exception as exc:
            logger.warning("Failed liking %s — %s on Apple Music: %s", seed.artist, seed.name, exc)

        if ytm_ok and apple_ok:
            msg = "Liked on YouTube Music & Apple Music."
        elif ytm_ok:
            msg = "Liked on YouTube Music (Apple Music catalog match unavailable)."
        elif apple_ok:
            msg = "Liked on Apple Music (YouTube Music match unavailable)."
        else:
            msg = "Could not match track on YouTube Music or Apple Music."

        self._notify_fn("ApYtMusic — Like Track", f"{seed.artist} — {seed.name}", msg)
        self._scrobbler.trigger_pending_flush()
        return ytm_ok, apple_ok

    def dislike_and_skip_current_track(self, track: TrackInfo | None = None) -> Future[bool]:
        """Dislike on YTM, permanently blacklist in SQLite, and immediately skip in Music.app."""
        with self._lock:
            seed = track or self._last_track
        return self._executor.submit(self._run_dislike_job, seed)

    def _run_dislike_job(self, seed: TrackInfo | None) -> bool:
        if seed is None or not seed.is_valid:
            seed = self._music.get_current_track()
        if seed is None or not seed.is_valid:
            logger.info("Dislike & Skip ignored: no currently playing track found.")
            return False

        norm_key = make_normalized_key(seed.name, seed.artist)
        known_vid = self._lookup_queue_video_id(norm_key) or (
            self._cache.get_ytm_video_id(normalized_key=norm_key, storefront=self.config.storefront) or ""
        )

        # Persist to permanent SQLite blacklist immediately before network/skip
        self._cache.add_blacklist(
            normalized_key=norm_key,
            ytm_video_id=known_vid,
            title=seed.name,
            artist=seed.artist,
        )
        with self._lock:
            self._invalidate_caches_locked()

        if self._dry_run:
            logger.info("[DRY-RUN] Blacklisted & would Dislike/Skip %s — %s", seed.artist, seed.name)
            return True

        # Immediately skip to next track in Music.app
        self._music.next_track()

        ytm_disliked = False
        try:
            vid = known_vid or (self._scrobbler.resolve_ytm_video_id(seed) or "")
            if vid:
                if vid != known_vid:
                    self._cache.add_blacklist(
                        normalized_key=norm_key,
                        ytm_video_id=vid,
                        title=seed.name,
                        artist=seed.artist,
                    )
                self._ytm.rate_song(vid, "DISLIKE")
                ytm_disliked = True
        except AuthError as exc:
            self._handle_auth_error(exc)
            return False
        except Exception as exc:
            logger.warning("Failed sending YTM DISLIKE for %s — %s: %s", seed.artist, seed.name, exc)

        body = (
            "Disliked on YouTube Music, permanently blacklisted, and skipped."
            if ytm_disliked
            else "Permanently blacklisted locally and skipped."
        )
        self._notify_fn("ApYtMusic — Track Blocked", f"{seed.artist} — {seed.name}", body)
        self._scrobbler.trigger_pending_flush()
        return True

    def _resolve_apple_catalog_id(self, track: TrackInfo) -> str | None:
        norm_key = make_normalized_key(track.name, track.artist)
        sf = self.config.storefront

        queued_cid = self._lookup_queue_catalog_id(norm_key)
        if queued_cid:
            return queued_cid

        cached = self._cache.get_match(normalized_key=norm_key, storefront=sf)
        if cached is not None and cached.catalog_id:
            return cached.catalog_id

        term = f"{track.artist} {track.name}".strip()
        candidates = self._apple.search_songs(term, storefront=sf, limit=10)
        matched = select_best_apple_match(track, candidates)
        if matched is not None:
            self._cache.put_match(matched, storefront=sf)
            return matched.catalog_id
        return None

    # ------------------------------------------------------------------
    # menuWillOpen_ In-Memory Smart Pre-Warming (Default ON, Zero Idle Cost)
    # ------------------------------------------------------------------

    def prewarm_current_track(self) -> Future[tuple[list[AppleTrack], RadioMatchStats]] | None:
        """Asynchronously resolve YTM radio + Apple IDs in memory when menu opens."""
        if self._dry_run:
            return None

        with self._lock:
            if self._paused or self._status in (AppStatus.AUTH_ERROR, AppStatus.UPDATING):
                return None
            seed = self._last_track
            if seed is None or not seed.is_valid:
                return None

            key = self._make_session_key(seed)

            if self._hot_standby_key == key and self._active_queue:
                return None

            if (
                self._prewarm_key == key
                and self._prewarm_result is not None
                and (self._clock() - self._prewarm_timestamp) < self.config.prewarm_ttl_seconds
            ):
                return self._prewarm_future

            if (
                self._prewarm_key == key
                and self._prewarm_future is not None
                and not self._prewarm_future.done()
            ):
                return self._prewarm_future

            self._prewarm_key = key
            self._prewarm_result = None
            self._prewarm_timestamp = 0.0
            if self._status == AppStatus.IDLE:
                self._set_status_locked(AppStatus.PREWARMING, seed.name)

            fut = self._executor.submit(self._run_prewarm_job, key, seed)
            self._prewarm_future = fut
            return fut

    def _run_prewarm_job(
        self,
        key: _PrewarmKey,
        seed: TrackInfo,
    ) -> tuple[list[AppleTrack], RadioMatchStats]:
        try:
            tracks, stats = self._resolve_radio_tracks(seed, key[1])
            with self._lock:
                if self._prewarm_key == key:
                    self._prewarm_result = (tracks, stats)
                    self._prewarm_timestamp = self._clock()
                    if self._status == AppStatus.PREWARMING:
                        self._set_status_locked(AppStatus.IDLE, "")
            logger.debug("Pre-warmed %d tracks in memory for %s — %s", len(tracks), seed.artist, seed.name)
            return tracks, stats
        except AuthError as exc:
            with self._lock:
                if self._prewarm_key == key:
                    self._invalidate_prewarm_locked()
            self._handle_auth_error(exc)
            raise
        except Exception:
            logger.exception("Pre-warm failed for %s — %s", seed.artist, seed.name)
            with self._lock:
                if self._prewarm_key == key:
                    self._invalidate_prewarm_locked()
                if self._status == AppStatus.PREWARMING:
                    self._set_status_locked(AppStatus.IDLE, "")
            return [], RadioMatchStats(0, key[1], 0)

    def _get_or_await_prewarm(
        self,
        key: _PrewarmKey,
    ) -> tuple[list[AppleTrack], RadioMatchStats] | None:
        """Return fresh cached pre-warm tracks, or await an in-flight pre-warm Future."""
        with self._lock:
            if self._prewarm_key != key:
                return None
            if (
                self._prewarm_result is not None
                and (self._clock() - self._prewarm_timestamp) < self.config.prewarm_ttl_seconds
            ):
                tracks, stats = self._prewarm_result
                return list(tracks), stats
            fut = self._prewarm_future

        if fut is None:
            return None

        logger.debug("Attaching to in-flight pre-warm Future for %s", key)
        tracks, stats = fut.result()
        return (list(tracks), stats) if tracks else None

    # ------------------------------------------------------------------
    # Explicit User Radio Triggers (Start / Refresh / Hotkey)
    # ------------------------------------------------------------------

    def start_radio_from_current_track(self, track: TrackInfo | None = None) -> Future[None]:
        """Explicitly build (or attach to pre-warm / Hot-Standby) and play YTM Live Radio."""
        return self._submit_user_radio(track=track, force_refresh=False)

    def refresh_radio(self, track: TrackInfo | None = None) -> Future[None]:
        """Explicitly re-roll a brand-new YTM Live Radio session from the current track."""
        return self._submit_user_radio(track=track, force_refresh=True)

    trigger_manual_radio = start_radio_from_current_track

    def _submit_user_radio(self, *, track: TrackInfo | None, force_refresh: bool) -> Future[None]:
        self._standby_debouncer.cancel()
        with self._lock:
            if self._status == AppStatus.AUTH_ERROR:
                self._paused = False
                self._paused_by_auth_error = False
                self._auth_error_service = ""
                self._auth_error_message = ""
                self._set_status_locked(AppStatus.IDLE, "")
            if force_refresh:
                self._invalidate_caches_locked()
            seed = track or self._last_track
            self._job_seq += 1
            job_id = self._job_seq

        return self._executor.submit(self._run_user_radio_job, job_id, seed, force_refresh)

    def _run_user_radio_job(
        self,
        job_id: int,
        seed: TrackInfo | None,
        force_refresh: bool,
    ) -> None:
        if seed is None or not seed.is_valid:
            seed = self._music.get_current_track()
        if seed is None or not seed.is_valid:
            logger.info("Radio trigger ignored: no currently playing track found.")
            self._finish_job_status(job_id)
            return

        if self._dry_run:
            logger.info(
                "[DRY-RUN] Would %s %d-track radio from %s — %s (resume_mode=%s)",
                "refresh" if force_refresh else "start",
                self.config.playlist_size,
                seed.artist,
                seed.name,
                self.config.resume_mode.value,
            )
            return

        size = self.config.playlist_size
        resume_mode = self.config.resume_mode
        key = self._make_session_key(seed, size=size)

        try:
            if resume_mode == ResumeMode.PAUSE_AND_START_FRESH:
                self._music.pause_playback()

            # Fast Path 1: Hot-Standby already wrote & synced YTM Live Radio for this exact track!
            if not force_refresh:
                with self._lock:
                    standby_ready = self._hot_standby_key == key and bool(self._active_queue)
                    first_entry = self._active_queue[0] if standby_ready else None

                if standby_ready and first_entry is not None:
                    logger.info(
                        "Hot-Standby hit for %s — %s (%d tracks); launching playback immediately.",
                        seed.artist,
                        seed.name,
                        len(self._active_queue),
                    )
                    started = self._music.play_playlist(
                        self.config.playlist_name,
                        resume_mode=resume_mode,
                        expected_first_title=first_entry.title,
                        seed_duration_ms=seed.duration_ms,
                    )
                    with self._lock:
                        self._hot_standby_key = None
                    logger.info("Hot-Standby playback launched (started=%s)", started)
                    self._finish_job_status(job_id, detail=f"Radio: {seed.name}")
                    self._scrobbler.trigger_pending_flush()
                    return

            self._set_status(AppStatus.UPDATING, f"({size} tracks) {seed.name}")

            # Fast Path 2: Attach to in-flight or completed menuWillOpen_ pre-warm Future.
            resolved: tuple[list[AppleTrack], RadioMatchStats] | None = None
            if not force_refresh:
                resolved = self._get_or_await_prewarm(key)

            # Cold Path / Force Refresh: Fetch YTM chained radio + parallel Apple Music matching.
            if resolved is None:
                matched_tracks, match_stats = self._resolve_radio_tracks(seed, size, job_id=job_id)
            else:
                matched_tracks, match_stats = resolved

            if not matched_tracks or self._is_job_stale(job_id):
                if not matched_tracks:
                    logger.warning("Could not match Apple Music songs for seed %r", seed.name)
                self._finish_job_status(job_id)
                return

            entries = self._write_playlist_and_cache(job_id, matched_tracks, match_stats)
            if entries is None or self._is_job_stale(job_id):
                return

            synced = self._music.wait_for_playlist_sync(
                self.config.playlist_name,
                expected_min_tracks=1,
                expected_first_title=entries[0].title,
                max_wait_seconds=self.config.sync_max_wait_seconds,
            )

            if self._is_job_stale(job_id):
                return

            if not synced:
                logger.warning(
                    "Skipping playback launch: %r did not sync track 1 (%r) within %.1fs; avoiding stale playback.",
                    self.config.playlist_name,
                    entries[0].title,
                    self.config.sync_max_wait_seconds,
                )
                self._finish_job_status(job_id, detail="iCloud sync delayed — retry Start")
                return

            started = self._music.play_playlist(
                self.config.playlist_name,
                resume_mode=resume_mode,
                expected_first_title=entries[0].title,
                seed_duration_ms=seed.duration_ms,
            )
            with self._lock:
                self._hot_standby_key = None
            logger.info(
                "Radio ready (%d/%d tracks, %d cached, playback_started=%s, resume=%s) for %s — %s",
                match_stats.matched_count,
                match_stats.requested_size,
                match_stats.cached_count,
                started,
                resume_mode.value,
                seed.artist,
                seed.name,
            )
            self._finish_job_status(job_id, detail=f"Radio: {seed.name}")
            self._scrobbler.trigger_pending_flush()
        except AuthError as exc:
            if self.status != AppStatus.AUTH_ERROR:
                self._handle_auth_error(exc)
        except Exception:
            logger.exception("Error while building radio for %s — %s", seed.artist, seed.name)
            self._finish_job_status(job_id)

    # ------------------------------------------------------------------
    # Optional Hot-Standby Pipeline (Default OFF, 6.0s Debounced)
    # ------------------------------------------------------------------

    def _on_hot_standby_debounced(self, track: TrackInfo) -> None:
        with self._lock:
            if (
                self._dry_run
                or self._paused
                or self._status in (AppStatus.AUTH_ERROR, AppStatus.UPDATING)
                or not self.config.hot_standby_enabled
            ):
                return
            if self._last_track is None or self._last_track.identity_tuple() != track.identity_tuple():
                return
            if self._find_queue_index(track) is not None:
                return
            size = self.config.playlist_size
            key = self._make_session_key(track, size=size)
            if self._hot_standby_key == key:
                return
            self._job_seq += 1
            job_id = self._job_seq

        logger.info(
            "Hot-Standby preloading %d-track playlist silently for %s — %s",
            size,
            track.artist,
            track.name,
        )
        self._executor.submit(self._run_hot_standby_job, job_id, key, track)

    def _run_hot_standby_job(self, job_id: int, key: _PrewarmKey, seed: TrackInfo) -> None:
        try:
            resolved = self._get_or_await_prewarm(key)
            if resolved is None:
                matched_tracks, match_stats = self._resolve_radio_tracks(seed, key[1], job_id=job_id)
            else:
                matched_tracks, match_stats = resolved

            if not matched_tracks or self._is_job_stale(job_id):
                return

            entries = self._write_playlist_and_cache(job_id, matched_tracks, match_stats)
            if entries is None or self._is_job_stale(job_id):
                return

            synced = self._music.wait_for_playlist_sync(
                self.config.playlist_name,
                expected_min_tracks=1,
                expected_first_title=entries[0].title,
                max_wait_seconds=self.config.sync_max_wait_seconds,
            )
            if not synced:
                logger.warning(
                    "Hot-Standby sync timed out for %s — %s; not marking standby ready.",
                    seed.artist,
                    seed.name,
                )
                return

            with self._lock:
                if job_id != self._job_seq or not self.config.hot_standby_enabled:
                    return
                if self._last_track is None or make_normalized_key(
                    self._last_track.name, self._last_track.artist
                ) != key[0]:
                    return
                self._hot_standby_key = key
                self._set_status_locked(AppStatus.READY_STANDBY, seed.name)

            logger.info(
                "Hot-Standby playlist synced & ready (%d tracks) for %s — %s",
                len(entries),
                seed.artist,
                seed.name,
            )
        except AuthError as exc:
            if self.status != AppStatus.AUTH_ERROR:
                self._handle_auth_error(exc)
        except Exception:
            logger.exception("Hot-Standby preload failed for %s — %s", seed.artist, seed.name)

    # ------------------------------------------------------------------
    # Chained YTM Fetch, Blacklist/Cooldown Filter & Parallel Resolution
    # ------------------------------------------------------------------

    def _resolve_radio_tracks(
        self,
        seed_track: TrackInfo,
        target_size: int,
        *,
        job_id: int | None = None,
    ) -> tuple[list[AppleTrack], RadioMatchStats]:
        ytm_seed = self._ytm.search_song(seed_track)
        if ytm_seed is None:
            return [], RadioMatchStats(0, target_size, 0)
        if job_id is not None and self._is_job_stale(job_id):
            return [], RadioMatchStats(0, target_size, 0)

        seed_norm_key = make_normalized_key(seed_track.name, seed_track.artist)
        self._cache.put_reverse_ytm_match(
            normalized_key=seed_norm_key,
            ytm_video_id=ytm_seed.video_id,
            title=ytm_seed.title,
            artist=ytm_seed.artist,
            duration_ms=ytm_seed.duration_ms,
            storefront=self.config.storefront,
        )

        raw_candidates = self._ytm.get_chained_radio_tracks(
            ytm_seed.video_id,
            target_size=target_size,
            seed_track=ytm_seed,
        )
        if not raw_candidates:
            return [], RadioMatchStats(0, target_size, 0)
        if job_id is not None and self._is_job_stale(job_id):
            return [], RadioMatchStats(0, target_size, 0)

        return self._resolve_candidates_parallel(
            raw_candidates,
            target_size,
            seed_video_id=ytm_seed.video_id,
            seed_norm_key=seed_norm_key,
            job_id=job_id,
        )

    def _resolve_candidates_parallel(
        self,
        raw_candidates: list[YTMTrack],
        target_size: int,
        *,
        seed_video_id: str = "",
        seed_norm_key: str = "",
        job_id: int | None = None,
    ) -> tuple[list[AppleTrack], RadioMatchStats]:
        """Filter blacklisted/cooldown candidates and resolve Apple Music IDs in strict YTM index order."""
        blacklisted_keys = self._cache.get_blacklisted_keys()
        blacklisted_vids = self._cache.get_blacklisted_video_ids()

        cooldown_days = self.cooldown_days
        if cooldown_days > 0:
            cooldown_keys, cooldown_vids = self._cache.get_recent_completed_keys(cooldown_days)
        else:
            cooldown_keys, cooldown_vids = set(), set()

        # Pre-filter candidates before hitting Apple Music catalog (never filtering position-0 seed!)
        filtered_candidates: list[tuple[bool, YTMTrack]] = []
        for raw_idx, ytm_track in enumerate(raw_candidates):
            norm_key = make_normalized_key(ytm_track.title, ytm_track.artist)
            is_explicit_seed = raw_idx == 0 and (
                ytm_track.video_id == seed_video_id or norm_key == seed_norm_key
            )
            if not is_explicit_seed:
                if ytm_track.video_id in blacklisted_vids or norm_key in blacklisted_keys:
                    logger.debug("Filtered blacklisted YTM candidate: %s — %s", ytm_track.artist, ytm_track.title)
                    continue
                if cooldown_days > 0 and (
                    ytm_track.video_id in cooldown_vids or norm_key in cooldown_keys
                ):
                    logger.debug(
                        "Filtered recently played candidate (%dd cooldown): %s — %s",
                        cooldown_days,
                        ytm_track.artist,
                        ytm_track.title,
                    )
                    continue
            filtered_candidates.append((is_explicit_seed, ytm_track))

        total = len(filtered_candidates)
        slots: list[AppleTrack | None] = [None] * total
        was_cached: list[bool] = [False] * total
        uncached: list[tuple[int, YTMTrack]] = []
        sf = self.config.storefront

        # Pass 1: Instant SQLite cache hits (zero network calls)
        for idx, (_is_seed, ytm_track) in enumerate(filtered_candidates):
            norm_key = make_normalized_key(ytm_track.title, ytm_track.artist)
            cached = self._cache.get_match(
                ytm_video_id=ytm_track.video_id,
                normalized_key=norm_key,
                storefront=sf,
            )
            if cached is not None:
                slots[idx] = cached
                was_cached[idx] = True
            else:
                uncached.append((idx, ytm_track))

        # Pass 2: Concurrent Apple Music catalog lookup for uncached tracks (max_workers=5)
        if uncached:
            pool = self._ensure_match_executor()
            future_to_idx: dict[Future[AppleTrack | None], int] = {
                pool.submit(self._search_and_cache_apple, ytm_item): idx
                for idx, ytm_item in uncached
            }
            for fut in as_completed(future_to_idx):
                idx = future_to_idx[fut]
                try:
                    slots[idx] = fut.result()
                except AuthError:
                    for pending in future_to_idx:
                        pending.cancel()
                    raise
                except Exception as exc:
                    logger.debug("Catalog search failed for candidate idx=%d: %s", idx, exc)
                    slots[idx] = None

        if job_id is not None and self._is_job_stale(job_id):
            return [], RadioMatchStats(0, target_size, 0)

        # Pass 3: Reassemble strictly in ascending original YTM index order
        matched: list[AppleTrack] = []
        cached_selected = 0
        seen_cids: set[str] = set()
        seen_keys: set[str] = set()

        for idx in range(total):
            apple_track = slots[idx]
            if apple_track is None:
                continue
            is_explicit_seed = filtered_candidates[idx][0]
            if not is_explicit_seed:
                if apple_track.normalized_key in blacklisted_keys:
                    continue
                if cooldown_days > 0 and apple_track.normalized_key in cooldown_keys:
                    continue
            if apple_track.catalog_id in seen_cids or apple_track.normalized_key in seen_keys:
                continue
            seen_cids.add(apple_track.catalog_id)
            seen_keys.add(apple_track.normalized_key)
            matched.append(apple_track)
            if was_cached[idx]:
                cached_selected += 1
            if len(matched) >= target_size:
                break

        stats = RadioMatchStats(
            matched_count=len(matched),
            requested_size=target_size,
            cached_count=cached_selected,
        )
        return matched, stats

    def _search_and_cache_apple(self, ytm_track: YTMTrack) -> AppleTrack | None:
        sf = self.config.storefront
        term = f"{ytm_track.artist} {ytm_track.title}".strip()
        candidates = self._apple.search_songs(term, storefront=sf, limit=10)
        matched = select_best_apple_match(ytm_track, candidates)
        if matched is not None:
            self._cache.put_match(matched, storefront=sf)
            logger.debug(
                "Matched %r (%s) -> Apple ID %s (score=%.2f)",
                ytm_track.title,
                ytm_track.video_id,
                matched.catalog_id,
                matched.score,
            )
        else:
            logger.debug("No Apple Music catalog match for %s — %s", ytm_track.artist, ytm_track.title)
        return matched

    def _write_playlist_and_cache(
        self,
        job_id: int,
        matched_tracks: list[AppleTrack],
        match_stats: RadioMatchStats,
    ) -> list[RadioQueueEntry] | None:
        playlist_id = self._ensure_playlist_id()
        catalog_ids = [t.catalog_id for t in matched_tracks]

        self._apple.replace_playlist_tracks(
            playlist_id,
            catalog_ids,
            clear_local_callback=lambda: self._music.clear_playlist_tracks(self.config.playlist_name),
        )

        entries = [
            RadioQueueEntry(
                position=idx,
                apple_catalog_id=t.catalog_id,
                ytm_video_id=t.ytm_video_id,
                title=t.title,
                artist=t.artist,
                normalized_key=t.normalized_key,
                duration_ms=t.duration_ms,
            )
            for idx, t in enumerate(matched_tracks)
        ]

        with self._lock:
            if job_id != self._job_seq:
                return None
            self._active_queue = entries
            self._last_match_stats = match_stats
        self._cache.replace_radio_queue(entries)
        return entries

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _find_queue_index(self, track: TrackInfo) -> int | None:
        """Return index of `track` inside the active radio queue, or None if external."""
        target_key = make_normalized_key(track.name, track.artist)
        target_title_norm = normalize_title(track.name)

        with self._lock:
            queue = list(self._active_queue)

        for idx, entry in enumerate(queue):
            if entry.normalized_key == target_key:
                return idx

        for idx, entry in enumerate(queue):
            if normalize_title(entry.title) == target_title_norm:
                s = score_candidate(
                    source_title=track.name,
                    source_artist=track.artist,
                    source_duration_ms=track.duration_ms,
                    cand_title=entry.title,
                    cand_artist=entry.artist,
                    cand_duration_ms=entry.duration_ms,
                )
                if s >= 0.85:
                    return idx
        return None

    def _is_job_stale(self, job_id: int) -> bool:
        with self._lock:
            return job_id != self._job_seq or self._paused

    def _ensure_playlist_id(self) -> str:
        with self._lock:
            cached_id = self._playlist_id
        pid = self._apple.find_or_create_playlist(
            self.config.playlist_name,
            cached_playlist_id=cached_id,
        )
        if pid != cached_id:
            with self._lock:
                self._playlist_id = pid
            self._cache.set_meta("playlist_id", pid)
        return pid

    def _finish_job_status(self, job_id: int, detail: str = "") -> None:
        with self._lock:
            if job_id != self._job_seq:
                return
            if self._status == AppStatus.AUTH_ERROR:
                return
            if self._paused:
                self._set_status_locked(AppStatus.PAUSED, "Paused")
            else:
                self._set_status_locked(AppStatus.IDLE, detail)

    def _handle_auth_error(self, exc: AuthError) -> None:
        logger.error("Authentication error detected: %s", exc)
        self._standby_debouncer.cancel()
        with self._lock:
            was_user_paused = self._paused and not self._paused_by_auth_error
            self._paused = True
            self._paused_by_auth_error = not was_user_paused
            self._auth_error_service = exc.service
            self._auth_error_message = exc.message
            self._invalidate_caches_locked()
            self._set_status_locked(AppStatus.AUTH_ERROR, f"{exc.service} credentials expired")

        service_label = "YouTube Music" if exc.service == "ytm" else "Apple Music"
        body = exc.message or "Worker paused. Run apyt-music-setup to refresh tokens, then resume."
        self._notify_fn(
            "ApYtMusic — Authentication Required",
            f"{service_label} credentials expired",
            body,
        )
        if self._on_auth_error is not None:
            try:
                self._on_auth_error(exc)
            except Exception:
                logger.exception("Error in on_auth_error callback")

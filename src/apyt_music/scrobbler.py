"""Zero-polling listening session tracker and two-way YouTube Music telemetry scrobbler."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from apyt_music.cache import TrackCache
from apyt_music.matcher import make_normalized_key
from apyt_music.models import AuthError, PendingScrobble, TrackInfo
from apyt_music.ytm_client import YTMClient

logger = logging.getLogger(__name__)

EARLY_SKIP_THRESHOLD_SEC = 20.0
MIN_SCROBBLE_SEC = 30.0
LONG_LISTEN_SCROBBLE_SEC = 120.0
MIN_SCROBBLE_FRACTION = 0.50

MAX_PENDING_RETRIES = 5
MAX_PENDING_AGE_DAYS = 7
DEFAULT_RETRY_SPACING_SEC = 1.5
DEFAULT_INITIAL_RETRY_DELAY_SEC = 15.0


def is_qualifying_scrobble(net_listened_sec: float, duration_sec: float) -> bool:
    """Return True when a session qualifies for YouTube Music history + watchtime sync."""
    if net_listened_sec < MIN_SCROBBLE_SEC:
        return False
    if duration_sec <= 0:
        return True
    return (net_listened_sec >= MIN_SCROBBLE_FRACTION * duration_sec) or (
        net_listened_sec >= LONG_LISTEN_SCROBBLE_SEC
    )


@dataclass(slots=True)
class _ActiveSession:
    track: TrackInfo
    normalized_key: str
    accumulated_sec: float
    playing_since: float | None
    started_wall_time: float
    ever_played: bool


class ListeningScrobbler:
    """Event-driven tracker that computes net listening durations and syncs YTM playback + watchtime."""

    def __init__(
        self,
        *,
        cache: TrackCache,
        ytm: YTMClient,
        executor: ThreadPoolExecutor,
        is_enabled_fn: Callable[[], bool] = lambda: True,
        is_paused_fn: Callable[[], bool] = lambda: False,
        storefront_fn: Callable[[], str] = lambda: "tr",
        radio_queue_lookup: Callable[[str], str | None] | None = None,
        on_auth_error: Callable[[AuthError], None] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        retry_spacing_sec: float = DEFAULT_RETRY_SPACING_SEC,
        initial_retry_delay_sec: float = DEFAULT_INITIAL_RETRY_DELAY_SEC,
        dry_run: bool = False,
    ) -> None:
        self._cache = cache
        self._ytm = ytm
        self._executor = executor
        self._is_enabled = is_enabled_fn
        self._is_paused = is_paused_fn
        self._storefront_fn = storefront_fn
        self._radio_queue_lookup = radio_queue_lookup
        self._on_auth_error = on_auth_error
        self._monotonic = monotonic_clock
        self._wall_clock = wall_clock
        self._sleep_fn = sleep_fn
        self._retry_spacing_sec = max(0.0, float(retry_spacing_sec))
        self._initial_retry_delay_sec = max(0.0, float(initial_retry_delay_sec))
        self._dry_run = dry_run

        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._session: _ActiveSession | None = None

    # ------------------------------------------------------------------
    # Event-Driven Playback State Tracking (Zero Polling)
    # ------------------------------------------------------------------

    def handle_playback_event(self, track: TrackInfo) -> Future[None] | None:
        """Process a com.apple.Music.playerInfo state event (`Playing`, `Paused`, `Stopped`)."""
        now_mono = self._monotonic()
        now_wall = self._wall_clock()
        finalized: tuple[TrackInfo, str, float, float] | None = None
        should_poke_pending = False

        with self._lock:
            state = track.player_state

            # 1. Explicit Stopped state finalizes any active session immediately
            if state == "Stopped":
                finalized = self._pop_active_session_locked(now_mono)
            elif track.is_valid:
                incoming_key = make_normalized_key(track.name, track.artist)
                cur = self._session

                if cur is not None and cur.normalized_key == incoming_key:
                    # Same song (e.g., Pause, Resume, metadata tweak, or Smart Resume handoff)
                    if track.duration_ms > 0 and cur.track.duration_ms <= 0:
                        cur.track = track

                    if track.is_playing:
                        cur.ever_played = True
                        if cur.playing_since is None:
                            cur.playing_since = now_mono
                    else:
                        if cur.playing_since is not None:
                            cur.accumulated_sec += max(0.0, now_mono - cur.playing_since)
                            cur.playing_since = None
                else:
                    # Different song arrived -> finalize previous song first
                    finalized = self._pop_active_session_locked(now_mono)
                    if track.is_playing:
                        self._session = _ActiveSession(
                            track=track,
                            normalized_key=incoming_key,
                            accumulated_sec=0.0,
                            playing_since=now_mono,
                            started_wall_time=now_wall,
                            ever_played=True,
                        )
                        should_poke_pending = True

        fut: Future[None] | None = None
        if finalized is not None:
            prev_track, prev_key, raw_sec, started_at = finalized
            fut = self._executor.submit(
                self._finalize_and_sync,
                prev_track,
                prev_key,
                raw_sec,
                started_at,
            )
        elif should_poke_pending and self._can_network_sync():
            if self._cache.pending_scrobbles_count() > 0:
                fut = self._executor.submit(self.flush_pending_scrobbles)

        return fut

    def flush(self, *, wait: bool = True) -> Future[None] | None:
        """Finalize any currently active listening session on clean shutdown."""
        now_mono = self._monotonic()
        with self._lock:
            finalized = self._pop_active_session_locked(now_mono)

        if finalized is None:
            return None

        prev_track, prev_key, raw_sec, started_at = finalized
        if wait:
            self._finalize_and_sync(prev_track, prev_key, raw_sec, started_at)
            return None
        return self._executor.submit(
            self._finalize_and_sync,
            prev_track,
            prev_key,
            raw_sec,
            started_at,
        )

    def trigger_pending_flush(self) -> Future[int] | None:
        """Asynchronously flush due offline scrobbles on user/network activity (zero timers)."""
        if not self._can_network_sync():
            return None
        if self._cache.pending_scrobbles_count() <= 0:
            return None
        return self._executor.submit(self.flush_pending_scrobbles)

    def _pop_active_session_locked(
        self,
        now_mono: float,
    ) -> tuple[TrackInfo, str, float, float] | None:
        cur = self._session
        self._session = None
        if cur is None or not cur.ever_played:
            return None

        total_sec = cur.accumulated_sec
        if cur.playing_since is not None:
            total_sec += max(0.0, now_mono - cur.playing_since)

        return cur.track, cur.normalized_key, max(0.0, total_sec), cur.started_wall_time

    def _can_network_sync(self) -> bool:
        return (not self._dry_run) and self._is_enabled() and (not self._is_paused())

    # ------------------------------------------------------------------
    # Reverse Lookup (Apple Music -> YTM videoId with 30-Day Cache)
    # ------------------------------------------------------------------

    def resolve_ytm_video_id(self, track: TrackInfo) -> str | None:
        """Resolve a playing track to a YTM videoId using queue + SQLite cache before network search."""
        norm_key = make_normalized_key(track.name, track.artist)
        sf = self._storefront_fn()

        # 1. Active radio queue (0 network calls)
        if self._radio_queue_lookup is not None:
            vid = self._radio_queue_lookup(norm_key)
            if vid:
                return vid

        # 2. SQLite 30-day track_matches cache (0 network calls)
        cached_vid = self._cache.get_ytm_video_id(normalized_key=norm_key, storefront=sf)
        if cached_vid:
            return cached_vid

        # 3. Authenticated YTM song search + cache write
        found = self._ytm.search_song(track, limit=8)
        if found is None:
            return None

        self._cache.put_reverse_ytm_match(
            normalized_key=norm_key,
            ytm_video_id=found.video_id,
            title=found.title,
            artist=found.artist,
            duration_ms=found.duration_ms,
            storefront=sf,
        )
        return found.video_id

    # ------------------------------------------------------------------
    # Session Classification, Telemetry Dispatch, and Offline Retry Queue
    # ------------------------------------------------------------------

    def _finalize_and_sync(
        self,
        track: TrackInfo,
        norm_key: str,
        raw_listened_sec: float,
        played_at: float,
    ) -> None:
        duration_sec = max(0.0, track.duration_ms / 1000.0)
        net_sec = min(raw_listened_sec, duration_sec) if duration_sec > 0 else raw_listened_sec
        net_sec = max(0.0, net_sec)

        qualifies = is_qualifying_scrobble(net_sec, duration_sec)
        is_early_skip = (not qualifies) and (net_sec < EARLY_SKIP_THRESHOLD_SEC)

        # Look up any already-known videoId locally without network I/O for non-qualifying plays
        known_vid = ""
        if self._radio_queue_lookup is not None:
            known_vid = self._radio_queue_lookup(norm_key) or ""
        if not known_vid:
            known_vid = self._cache.get_ytm_video_id(
                normalized_key=norm_key,
                storefront=self._storefront_fn(),
            ) or ""

        history_id = self._cache.record_play_history(
            normalized_key=norm_key,
            track_name=track.name,
            artist=track.artist,
            album=track.album,
            duration_sec=duration_sec,
            listened_sec=net_sec,
            completed=qualifies,
            skipped=is_early_skip,
            ytm_video_id=known_vid,
            synced_to_ytm=False,
            played_at=played_at,
        )

        if is_early_skip:
            logger.debug(
                "Recorded early skip (%.1fs < %.0fs): %s — %s",
                net_sec,
                EARLY_SKIP_THRESHOLD_SEC,
                track.artist,
                track.name,
            )
            return

        if not qualifies:
            logger.debug(
                "Recorded partial listen locally (%.1fs / %.1fs): %s — %s",
                net_sec,
                duration_sec,
                track.artist,
                track.name,
            )
            return

        if not self._can_network_sync():
            logger.debug(
                "Recorded qualifying listen locally (YTM sync disabled/paused/dry-run): %s — %s (%.1fs)",
                track.artist,
                track.name,
                net_sec,
            )
            return

        vid = known_vid
        try:
            if not vid:
                vid = self.resolve_ytm_video_id(track) or ""
            if not vid:
                logger.info("Qualifying listen could not be matched on YTM: %s — %s", track.artist, track.name)
                return

            self._ytm.report_listen(vid, listened_sec=net_sec, duration_sec=duration_sec)
            self._cache.mark_play_history_synced(history_id, ytm_video_id=vid)
        except AuthError as exc:
            logger.error("YTM telemetry auth failure: %s", exc)
            if self._on_auth_error is not None:
                self._on_auth_error(exc)
            return
        except Exception as exc:
            logger.warning(
                "Transient error syncing YTM telemetry for %s — %s (%s); queuing for retry.",
                track.artist,
                track.name,
                exc,
            )
            self._cache.enqueue_pending_scrobble(
                history_id=history_id,
                normalized_key=norm_key,
                track_name=track.name,
                artist=track.artist,
                album=track.album,
                ytm_video_id=vid,
                listened_sec=net_sec,
                duration_sec=duration_sec,
                played_at=played_at,
                next_retry_at=self._wall_clock() + self._initial_retry_delay_sec,
            )
            return

        # Piggyback gentle flush of any older queued offline scrobbles
        if self._cache.pending_scrobbles_count() > 0:
            self.flush_pending_scrobbles()

    def flush_pending_scrobbles(self) -> int:
        """Gently flush due offline scrobbles spaced by ~1.5s. Returns count synced."""
        if not self._can_network_sync():
            return 0
        if not self._flush_lock.acquire(blocking=False):
            return 0

        synced_count = 0
        try:
            due_items = self._cache.get_due_pending_scrobbles(
                max_retries=MAX_PENDING_RETRIES,
                max_age_days=MAX_PENDING_AGE_DAYS,
            )
            for idx, item in enumerate(due_items):
                if not self._can_network_sync():
                    break
                if idx > 0 and self._retry_spacing_sec > 0:
                    self._sleep_fn(self._retry_spacing_sec)

                outcome = self._attempt_pending_item(item)
                if outcome == "synced":
                    synced_count += 1
                elif outcome in ("auth_error", "transient_error"):
                    break
        finally:
            self._flush_lock.release()

        if synced_count > 0:
            logger.info("Flushed %d pending YTM scrobble(s) from offline queue.", synced_count)
        return synced_count

    def _attempt_pending_item(self, item: PendingScrobble) -> str:
        vid = item.ytm_video_id
        try:
            if not vid:
                vid = self.resolve_ytm_video_id(
                    TrackInfo(
                        name=item.track_name,
                        artist=item.artist,
                        album=item.album,
                        duration_ms=int(item.duration_sec * 1000),
                        player_state="Playing",
                    )
                ) or ""
            if not vid:
                # Track genuinely not on YTM -> remove so we don't retry forever
                self._cache.remove_pending_scrobble(item.id)
                return "unmatched"

            self._ytm.report_listen(
                vid,
                listened_sec=item.listened_sec,
                duration_sec=item.duration_sec,
            )
            if item.history_id is not None:
                self._cache.mark_play_history_synced(item.history_id, ytm_video_id=vid)
            self._cache.remove_pending_scrobble(item.id)
            return "synced"
        except AuthError as exc:
            logger.error("YTM auth error while flushing pending scrobbles: %s", exc)
            if self._on_auth_error is not None:
                self._on_auth_error(exc)
            return "auth_error"
        except Exception as exc:
            backoff = 30.0 * (2 ** item.retry_count)
            logger.debug(
                "Pending scrobble retry #%d failed for %s — %s (%s); next backoff=%.0fs",
                item.retry_count + 1,
                item.artist,
                item.track_name,
                exc,
                backoff,
            )
            self._cache.record_pending_scrobble_failure(
                item.id,
                ytm_video_id=vid,
                backoff_seconds=backoff,
                max_retries=MAX_PENDING_RETRIES,
            )
            return "transient_error"

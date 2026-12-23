"""Comprehensive tests for Phase 1 RadioEngine, parallel matching, pre-warm, Hot-Standby, and Smart Resume."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from apyt_music.applescript import SYNC_BACKOFF_SCHEDULE, MusicController
from apyt_music.cache import TrackCache
from apyt_music.config import AppConfig
from apyt_music.debounce import Debouncer
from apyt_music.engine import RadioEngine, parse_player_info
from apyt_music.matcher import make_normalized_key
from apyt_music.models import (
    AppStatus,
    AppleTrack,
    AuthError,
    ResumeMode,
    TrackInfo,
    YTMTrack,
)


class ImmediateDebouncer(Debouncer):
    """Test helper that invokes scheduled callbacks synchronously."""

    def __init__(self) -> None:
        super().__init__(delay_seconds=0.0)
        self.scheduled_count = 0
        self.cancelled_count = 0

    def schedule(self, callback, *args, **kwargs) -> None:  # type: ignore[override]
        self.scheduled_count += 1
        callback(*args, **kwargs)

    def cancel(self) -> None:
        self.cancelled_count += 1


class SyncExecutor(ThreadPoolExecutor):
    """Synchronous executor for deterministic unit tests."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        fut: Future[Any] = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except Exception as exc:
            fut.set_exception(exc)
        return fut


class FakeYTMClient:
    def __init__(
        self,
        radio_map: dict[str, list[YTMTrack]],
        *,
        raise_auth: bool = False,
        gate_event: threading.Event | None = None,
        entered_event: threading.Event | None = None,
    ) -> None:
        self.radio_map = radio_map
        self.raise_auth = raise_auth
        self.gate_event = gate_event
        self.entered_event = entered_event
        self.search_calls: list[TrackInfo] = []
        self.chained_calls: list[tuple[str, int]] = []
        self.rated_songs: list[tuple[str, str]] = []

    def search_song(self, track: TrackInfo, limit: int = 8) -> YTMTrack | None:
        self.search_calls.append(track)
        if self.entered_event is not None:
            self.entered_event.set()
        if self.gate_event is not None:
            self.gate_event.wait(timeout=5.0)
        if self.raise_auth:
            raise AuthError("ytm", "Expired cookie", status_code=401)
        return YTMTrack(
            video_id=f"vid_{track.name.lower().replace(' ', '_')}",
            title=track.name,
            artist=track.artist,
            duration_ms=track.duration_ms or 200_000,
        )

    def get_chained_radio_tracks(
        self,
        seed_video_id: str,
        *,
        target_size: int = 40,
        seed_track: YTMTrack | None = None,
    ) -> list[YTMTrack]:
        self.chained_calls.append((seed_video_id, target_size))
        if self.raise_auth:
            raise AuthError("ytm", "Expired cookie", status_code=401)
        return list(self.radio_map.get(seed_video_id, []))

    def rate_song(self, video_id: str, rating: str = "LIKE") -> None:
        if self.raise_auth:
            raise AuthError("ytm", "Expired cookie", status_code=401)
        self.rated_songs.append((video_id, rating))

    def report_listen(self, video_id: str, listened_sec: float, duration_sec: float, **kwargs) -> str:
        return "0123456789abcdef"

    def close(self) -> None:
        pass


class FakeAppleMusicClient:
    def __init__(
        self,
        *,
        raise_auth: bool = False,
        delay_by_term: dict[str, float] | None = None,
    ) -> None:
        self.raise_auth = raise_auth
        self.delay_by_term = delay_by_term or {}
        self._lock = threading.Lock()
        self.search_calls: list[str] = []
        self.replaced_tracks: list[tuple[str, list[str]]] = []
        self.rated_songs: list[tuple[str, int]] = []
        self.playlist_id = "p.LIVE_RADIO_01"

    def search_songs(self, term: str, *, storefront: str | None = None, limit: int = 10) -> list[AppleTrack]:
        delay = self.delay_by_term.get(term, 0.0)
        if delay > 0:
            time.sleep(delay)
        with self._lock:
            self.search_calls.append(term)
        if self.raise_auth:
            raise AuthError("apple_music", "Expired token", status_code=403)
        parts = term.split(" ", 1)
        artist = parts[0]
        title = parts[1] if len(parts) > 1 else term
        cid = f"am_{artist}_{title}".replace(" ", "_")
        return [AppleTrack(catalog_id=cid, title=title, artist=artist, duration_ms=200_000)]

    def find_or_create_playlist(self, name: str, cached_playlist_id: str | None = None) -> str:
        if self.raise_auth:
            raise AuthError("apple_music", "Expired token", status_code=401)
        return self.playlist_id

    def replace_playlist_tracks(self, playlist_id: str, catalog_ids: list[str], *, clear_local_callback=None) -> None:
        if self.raise_auth:
            raise AuthError("apple_music", "Expired token", status_code=401)
        with self._lock:
            self.replaced_tracks.append((playlist_id, list(catalog_ids)))

    def rate_song(self, catalog_id: str, value: int = 1) -> None:
        if self.raise_auth:
            raise AuthError("apple_music", "Expired token", status_code=401)
        with self._lock:
            self.rated_songs.append((catalog_id, value))

    def close(self) -> None:
        pass


class FakeMusicController(MusicController):
    def __init__(self, current_track: TrackInfo | None = None) -> None:
        self.current_track = current_track
        self.events: list[str] = []
        self.sync_waits: list[tuple[str, str]] = []
        self.played_calls: list[tuple[str, ResumeMode, str]] = []
        self.pause_calls: int = 0
        self.next_track_calls: int = 0

    def get_current_track(self) -> TrackInfo | None:
        return self.current_track

    def next_track(self) -> bool:
        self.next_track_calls += 1
        self.events.append("next_track")
        return True

    def pause_playback(self) -> bool:
        self.pause_calls += 1
        self.events.append("pause")
        return True

    def wait_for_playlist_sync(
        self,
        playlist_name: str,
        *,
        expected_min_tracks: int = 1,
        expected_first_title: str = "",
        max_wait_seconds: float = 10.0,
        **kwargs,
    ) -> bool:
        self.sync_waits.append((playlist_name, expected_first_title))
        self.events.append("sync")
        return True

    def play_playlist(
        self,
        playlist_name: str,
        *,
        resume_mode: ResumeMode = ResumeMode.SMART_SEEK,
        expected_first_title: str = "",
        seed_duration_ms: int = 0,
        **kwargs,
    ) -> bool:
        self.played_calls.append((playlist_name, resume_mode, expected_first_title))
        self.events.append(f"play:{resume_mode.value}")
        return True


def _make_ytm_batch(prefix: str, count: int) -> list[YTMTrack]:
    return [
        YTMTrack(
            video_id=f"{prefix}_vid_{i}",
            title=f"{prefix} Song {i}",
            artist=f"Artist{i}",
            duration_ms=200_000,
        )
        for i in range(count)
    ]


def test_parse_player_info_and_no_auto_start_radio(tmp_path: Path) -> None:
    paused = parse_player_info(
        {"Player State": "Paused", "Name": "Song A", "Artist": "Artist A", "Total Time": 210000}
    )
    assert paused is not None and not paused.is_playing

    ytm = FakeYTMClient(radio_map={"vid_song_a": _make_ytm_batch("Auto", 20)})
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    debouncer = ImmediateDebouncer()
    tracked_hooks: list[TrackInfo] = []

    cfg = AppConfig(config_dir=tmp_path, hot_standby_enabled=False)
    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=debouncer,
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        on_track_change=tracked_hooks.append,
        notify_fn=lambda *_: True,
    )
    try:
        # Playing notification tracks state & fires future scrobble hook, but NEVER starts radio!
        assert engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Song A", "Artist": "Artist A", "Album": "Alb", "Total Time": 210000}
        )
        assert engine.last_track is not None
        assert engine.last_track.name == "Song A"
        assert len(tracked_hooks) == 1
        assert debouncer.scheduled_count == 0
        assert len(ytm.search_calls) == 0
        assert len(apple.search_calls) == 0
        assert len(music.played_calls) == 0

        # Duplicate playing notification is ignored
        assert not engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Song A", "Artist": "Artist A", "Album": "Alb", "Total Time": 210000}
        )
        assert len(tracked_hooks) == 1
    finally:
        engine.shutdown()


def test_configurable_15_and_40_playlist_size_and_refresh(tmp_path: Path) -> None:
    batch45 = _make_ytm_batch("Track", 45)
    ytm = FakeYTMClient(radio_map={"vid_seed_song": batch45})
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(config_dir=tmp_path, playlist_size=40)

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda *_: True,
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Seed Song", "Artist": "SeedArtist", "Total Time": 200000}
        )
        # Default 40 tracks
        engine.start_radio_from_current_track().result()
        assert ytm.chained_calls[-1] == ("vid_seed_song", 40)
        assert len(engine.active_queue) == 40
        assert len(apple.replaced_tracks[-1][1]) == 40

        # Switch to 15 songs and Refresh / Re-roll
        engine.set_playlist_size(15)
        engine.refresh_radio().result()
        assert ytm.chained_calls[-1] == ("vid_seed_song", 15)
        assert len(engine.active_queue) == 15
        assert len(apple.replaced_tracks[-1][1]) == 15
    finally:
        engine.shutdown()


def test_parallel_matching_preserves_strict_ytm_order_with_out_of_order_responses(tmp_path: Path) -> None:
    batch = _make_ytm_batch("Order", 15)
    # Reverse response delays so index 14 returns fastest and index 0 returns slowest!
    delays = {
        f"{t.artist} {t.title}": (15 - idx) * 0.008
        for idx, t in enumerate(batch)
    }

    cache = TrackCache(tmp_path / "cache.sqlite3")
    # Pre-populate SQLite cache for indices 2 and 7 so they hit cache with zero network calls
    for cached_idx in (2, 7):
        t = batch[cached_idx]
        cache.put_match(
            AppleTrack(
                catalog_id=f"cached_am_{cached_idx}",
                title=t.title,
                artist=t.artist,
                duration_ms=t.duration_ms,
                ytm_video_id=t.video_id,
                normalized_key=make_normalized_key(t.title, t.artist),
            ),
            storefront="tr",
        )

    ytm = FakeYTMClient(radio_map={"vid_order_seed": batch})
    apple = FakeAppleMusicClient(delay_by_term=delays)
    music = FakeMusicController()
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)

    # Use a real 5-worker parallel match pool!
    real_match_pool = ThreadPoolExecutor(max_workers=5)
    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=real_match_pool,
        notify_fn=lambda *_: True,
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Order Seed", "Artist": "Artist0", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()

        # Verify exact ascending YTM order 0..14 despite reversed network completion times
        actual_titles = [e.title for e in engine.active_queue]
        expected_titles = [t.title for t in batch]
        assert actual_titles == expected_titles

        # Verify SQLite cached tracks were NOT searched via Apple Music API
        assert len(apple.search_calls) == 13
        assert engine.active_queue[2].apple_catalog_id == "cached_am_2"
        assert engine.active_queue[7].apple_catalog_id == "cached_am_7"
    finally:
        real_match_pool.shutdown(wait=True)
        engine.shutdown()


def test_menu_prewarm_attaches_to_inflight_future_with_zero_duplicate_calls(tmp_path: Path) -> None:
    batch = _make_ytm_batch("Warm", 15)
    entered = threading.Event()
    gate = threading.Event()

    ytm = FakeYTMClient(radio_map={"vid_warm_seed": batch}, gate_event=gate, entered_event=entered)
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15, prewarm_ttl_seconds=120.0)
    now = [100.0]

    # Real 2-worker executor so pre-warm runs on worker 1 while Start Radio attaches on worker 2
    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        match_executor=SyncExecutor(max_workers=1),
        clock=lambda: now[0],
        notify_fn=lambda *_: True,
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Warm Seed", "Artist": "WarmArtist", "Total Time": 200000}
        )

        # User clicks ♫ menu icon -> menuWillOpen_ triggers in-memory pre-warm
        prewarm_fut = engine.prewarm_current_track()
        assert prewarm_fut is not None
        assert entered.wait(timeout=2.0)

        # Pre-warm must NOT touch Apple Music playlist or playback
        assert len(apple.replaced_tracks) == 0
        assert len(music.played_calls) == 0

        # While pre-warm is still blocked in flight, user clicks Start Radio!
        start_fut = engine.start_radio_from_current_track()
        time.sleep(0.05)  # Give start job a moment to attach to in-flight Future

        # Release YTM gate
        gate.set()
        start_fut.result(timeout=5.0)
        prewarm_fut.result(timeout=5.0)

        # Zero duplicate API calls: YTM searched and fetched ONLY ONCE!
        assert len(ytm.search_calls) == 1
        assert len(ytm.chained_calls) == 1
        assert len(apple.replaced_tracks) == 1
        assert len(music.played_calls) == 1

        # Refresh / Re-roll bypasses pre-warm cache and performs a fresh fetch
        engine.refresh_radio().result(timeout=5.0)
        assert len(ytm.search_calls) == 2
        assert len(ytm.chained_calls) == 2
    finally:
        engine.shutdown()


def test_hot_standby_default_off_vs_on_instant_play(tmp_path: Path) -> None:
    batch = _make_ytm_batch("Standby", 15)
    ytm = FakeYTMClient(radio_map={"vid_standby_song": batch})
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    debouncer = ImmediateDebouncer()
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15, hot_standby_enabled=True)

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=debouncer,
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda *_: True,
    )
    try:
        # Track change schedules 6s Hot-Standby debounce -> silently writes playlist WITHOUT playing
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Standby Song", "Artist": "StandbyArtist", "Total Time": 200000}
        )
        assert debouncer.scheduled_count == 1
        assert len(ytm.chained_calls) == 1
        assert len(apple.replaced_tracks) == 1
        assert len(music.sync_waits) == 1
        assert len(music.played_calls) == 0  # Playback NOT interrupted!
        assert engine.status == AppStatus.READY_STANDBY

        # User later clicks Start Radio for that same track -> INSTANT play, ZERO API/write/sync calls!
        ytm_before = len(ytm.chained_calls)
        apple_search_before = len(apple.search_calls)
        replace_before = len(apple.replaced_tracks)
        sync_before = len(music.sync_waits)

        engine.start_radio_from_current_track().result()
        assert len(ytm.chained_calls) == ytm_before
        assert len(apple.search_calls) == apple_search_before
        assert len(apple.replaced_tracks) == replace_before
        assert len(music.sync_waits) == sync_before
        assert len(music.played_calls) == 1
    finally:
        engine.shutdown()


def test_pause_and_start_fresh_pauses_before_api_work(tmp_path: Path) -> None:
    batch = _make_ytm_batch("Fresh", 15)
    music = FakeMusicController()
    order_log: list[str] = []

    class RecordingYTM(FakeYTMClient):
        def search_song(self, track: TrackInfo, limit: int = 8) -> YTMTrack | None:
            order_log.append("ytm_search")
            return super().search_song(track, limit=limit)

    ytm = RecordingYTM(radio_map={"vid_fresh_seed": batch})
    apple = FakeAppleMusicClient()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(
        config_dir=tmp_path,
        playlist_size=15,
        resume_mode=ResumeMode.PAUSE_AND_START_FRESH,
    )

    orig_pause = music.pause_playback

    def _rec_pause() -> bool:
        order_log.append("music_pause")
        return orig_pause()

    music.pause_playback = _rec_pause  # type: ignore[method-assign]

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda *_: True,
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Fresh Seed", "Artist": "Artist0", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        assert order_log[:2] == ["music_pause", "ytm_search"]
        assert music.pause_calls == 1
        assert music.played_calls[0][1] == ResumeMode.PAUSE_AND_START_FRESH
    finally:
        engine.shutdown()


def test_tightened_icloud_sync_backoff_schedule_and_10s_cap() -> None:
    slept: list[float] = []
    now = [0.0]

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    class SlowSyncController(MusicController):
        def __init__(self) -> None:
            self.checks = 0

        def inspect_playlist(self, playlist_name: str) -> tuple[bool, int, str]:
            self.checks += 1
            if self.checks >= 4:
                return True, 40, "First Radio Song"
            return False, 0, ""

    ctrl = SlowSyncController()
    synced = ctrl.wait_for_playlist_sync(
        "YTM Live Radio",
        expected_min_tracks=1,
        expected_first_title="First Radio Song",
        max_wait_seconds=10.0,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now[0],
    )
    assert synced is True
    assert slept == [0.25, 0.30, 0.40]

    # Timeout cap at exactly 10.0s following tightened schedule
    slept.clear()
    now[0] = 0.0

    class NeverSyncController(MusicController):
        def inspect_playlist(self, playlist_name: str) -> tuple[bool, int, str]:
            return False, 0, ""

    never = NeverSyncController()
    ok = never.wait_for_playlist_sync(
        "YTM Live Radio",
        expected_min_tracks=1,
        max_wait_seconds=10.0,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now[0],
    )
    assert ok is False
    assert slept == list(SYNC_BACKOFF_SCHEDULE)
    assert abs(sum(slept) - 10.0) < 1e-6


def test_smart_seek_buffering_wait_clamp_and_corrective_retry() -> None:
    now = [100.0]
    slept: list[float] = []
    seeks: list[float] = []

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    # Snapshots sequence:
    # 1. Pre-play capture: Playing "My Song" at 45.0s (duration 200.0s)
    # 2. Buffering check 1: Stopped (still buffering ALAC)
    # 3. Buffering check 2: Playing "My Song" (buffering done!)
    # 4. Read-back after 150ms verify: actual_pos=0.4s (drifted > 1.5s -> triggers corrective retry!)
    snapshots = [
        ("Playing", "My Song", 45.0, 200.0),
        ("Stopped", "My Song", 0.0, 200.0),
        ("Playing", "My Song", 0.1, 200.0),
        ("Playing", "My Song", 0.4, 200.0),
    ]

    class StubSmartSeekController(MusicController):
        def __init__(self) -> None:
            self.raw_starts: list[str] = []

        def get_playback_snapshot(self) -> tuple[str, str, float, float]:
            return snapshots.pop(0) if snapshots else ("Playing", "My Song", 45.5, 200.0)

        def start_playlist_raw(self, playlist_name: str) -> bool:
            self.raw_starts.append(playlist_name)
            now[0] += 0.20  # play pl took 200ms
            return True

        def set_player_position(self, position_sec: float) -> bool:
            seeks.append(position_sec)
            return True

    ctrl = StubSmartSeekController()
    ok = ctrl.play_playlist(
        "YTM Live Radio",
        resume_mode=ResumeMode.SMART_SEEK,
        expected_first_title="My Song",
        seed_duration_ms=200_000,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now[0],
    )
    assert ok is True
    assert ctrl.raw_starts == ["YTM Live Radio"]
    # Slept: 0.15s (buffering retry) + 0.15s (verify) + 0.25s (corrective retry)
    assert slept == [0.15, 0.15, 0.25]
    # Primary seek: 45.0 + (0.20 + 0.15) = 45.35; Corrective seek: 45.0 + (0.20 + 0.15 + 0.15 + 0.25) = 45.75
    assert len(seeks) == 2
    assert abs(seeks[0] - 45.35) < 1e-6
    assert abs(seeks[1] - 45.75) < 1e-6


def test_smart_seek_no_retry_when_accurate_and_clamps_near_track_end() -> None:
    now = [0.0]
    slept: list[float] = []
    seeks: list[float] = []

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    # Near track end (199.0s of 200.0s -> must clamp to 198.0s)
    snapshots = [
        ("Playing", "Ending Song", 199.0, 200.0),
        ("Playing", "Ending Song", 0.0, 200.0),
        ("Playing", "Ending Song", 198.1, 200.0),  # Within 1.5s of 198.0 -> no retry!
    ]

    class AccurateController(MusicController):
        def get_playback_snapshot(self) -> tuple[str, str, float, float]:
            return snapshots.pop(0)

        def start_playlist_raw(self, playlist_name: str) -> bool:
            now[0] += 0.3
            return True

        def set_player_position(self, position_sec: float) -> bool:
            seeks.append(position_sec)
            return True

    ctrl = AccurateController()
    assert ctrl.play_playlist(
        "YTM Live Radio",
        resume_mode=ResumeMode.SMART_SEEK,
        expected_first_title="Ending Song",
        seed_duration_ms=200_000,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now[0],
    )
    assert seeks == [198.0]
    assert slept == [0.15]


def test_auth_error_notifies_and_pauses_engine(tmp_path: Path) -> None:
    ytm = FakeYTMClient(radio_map={}, raise_auth=True)
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(config_dir=tmp_path)
    notifications: list[tuple[str, str, str]] = []

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda t, s, b: (notifications.append((t, s, b)), True)[1],
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Song X", "Artist": "Artist X", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        assert engine.status == AppStatus.AUTH_ERROR
        assert engine.paused is True
        assert len(notifications) == 1
        assert "YouTube Music" in notifications[0][1]
    finally:
        engine.shutdown()


def test_stale_playlist_triggers_nudge_and_never_plays_wrong_song(tmp_path: Path) -> None:
    slept: list[float] = []
    now = [0.0]

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    class StalePlaylistController(MusicController):
        def __init__(self) -> None:
            self.nudge_calls: list[str] = []

        def inspect_playlist(self, playlist_name: str) -> tuple[bool, int, str]:
            # Playlist exists with 15 tracks, but Track 1 is STILL the old song!
            return True, 15, "Rütbeni Bileceksin"

        def nudge_icloud_sync(self, playlist_name: str, marker: str = "") -> bool:
            self.nudge_calls.append(playlist_name)
            return True

    ctrl = StalePlaylistController()
    synced = ctrl.wait_for_playlist_sync(
        "YTM Live Radio",
        expected_min_tracks=1,
        expected_first_title="Posthumous Forgiveness",
        max_wait_seconds=10.0,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now[0],
    )
    assert synced is False
    assert ctrl.nudge_calls == ["YTM Live Radio"]  # Nudged once

    # Now verify RadioEngine refuses to call play_playlist when sync returns False
    batch = _make_ytm_batch("NewSeed", 15)
    ytm = FakeYTMClient(radio_map={"vid_posthumous_forgiveness": batch})
    apple = FakeAppleMusicClient()

    class UnsyncedMusicController(FakeMusicController):
        def wait_for_playlist_sync(self, *args, **kwargs) -> bool:
            self.sync_waits.append(("YTM Live Radio", kwargs.get("expected_first_title", "")))
            return False

    music = UnsyncedMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda *_: True,
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Posthumous Forgiveness", "Artist": "Tame Impala", "Total Time": 366000}
        )
        engine.start_radio_from_current_track().result()
        assert len(music.sync_waits) == 1
        assert len(music.played_calls) == 0  # NEVER plays stale previous playlist!
        assert "sync delayed" in engine.status_detail.lower()
    finally:
        engine.shutdown()


def test_expired_apple_media_user_token_notifies_and_pauses_engine(tmp_path: Path) -> None:
    batch = _make_ytm_batch("AuthCheck", 15)
    ytm = FakeYTMClient(radio_map={"vid_song_z": batch})

    class ExpiredMediaTokenApple(FakeAppleMusicClient):
        def search_songs(self, term: str, *, storefront: str | None = None, limit: int = 10) -> list[AppleTrack]:
            raise AuthError(
                "apple_music",
                "Apple Music media-user-token has expired and needs refresh via apyt-music-setup.",
                status_code=401,
            )

    apple = ExpiredMediaTokenApple()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)
    notifications: list[tuple[str, str, str]] = []

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda t, s, b: (notifications.append((t, s, b)), True)[1],
    )
    try:
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Song Z", "Artist": "Artist Z", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        assert engine.status == AppStatus.AUTH_ERROR
        assert engine.paused is True
        assert len(notifications) == 1
        assert "Apple Music" in notifications[0][1]
        assert "media-user-token" in notifications[0][2].lower()
    finally:
        engine.shutdown()


def test_dual_like_and_dislike_blacklist_skip_and_permanent_filtering(tmp_path: Path) -> None:
    seed_item = YTMTrack("vid_seed_hero", "Seed Hero", "ArtistSeed", duration_ms=200_000)
    blocked_item = YTMTrack("vid_annoying_song", "Annoying Song", "ArtistBad", duration_ms=200_000)
    good_items = _make_ytm_batch("Good", 10)
    radio_batch = [seed_item, blocked_item] + good_items

    ytm = FakeYTMClient(
        radio_map={
            "vid_seed_hero": radio_batch,
            "vid_annoying_song": [blocked_item] + good_items[:4],
        }
    )
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cache = TrackCache(tmp_path / "cache.sqlite3")
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)
    notifications: list[tuple[str, str, str]] = []

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        notify_fn=lambda t, s, b: (notifications.append((t, s, b)), True)[1],
    )
    try:
        # 1. Dual Like on current track
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Seed Hero", "Artist": "ArtistSeed", "Total Time": 200000}
        )
        ytm_liked, apple_liked = engine.like_current_track().result()
        assert ytm_liked is True and apple_liked is True
        assert ("vid_seed_hero", "LIKE") in ytm.rated_songs
        assert len(apple.rated_songs) == 1 and apple.rated_songs[0][1] == 1
        assert "YouTube Music & Apple Music" in notifications[-1][2]

        # 2. Dislike & Skip on "Annoying Song" -> YTM DISLIKE + SQLite blacklist + next_track()
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Annoying Song", "Artist": "ArtistBad", "Total Time": 200000}
        )
        assert engine.dislike_and_skip_current_track().result() is True
        assert music.next_track_calls == 1
        assert ("vid_annoying_song", "DISLIKE") in ytm.rated_songs
        assert cache.is_blacklisted(ytm_video_id="vid_annoying_song") is True
        assert cache.is_blacklisted(normalized_key="artistbad::annoying song") is True

        # 3. Future radio from Seed Hero MUST permanently exclude "Annoying Song"!
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Seed Hero", "Artist": "ArtistSeed", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        queued_titles = [e.title for e in engine.active_queue]
        assert "Annoying Song" not in queued_titles
        assert queued_titles[0] == "Seed Hero"

        # 4. If user explicitly plays the blacklisted track as seed Track 1, seed Track 1 is preserved
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "Annoying Song", "Artist": "ArtistBad", "Total Time": 200000}
        )
        engine.refresh_radio().result()
        assert engine.active_queue[0].title == "Annoying Song"
    finally:
        engine.shutdown()


def test_optional_cooldown_default_off_vs_5_days_and_menu_insights(tmp_path: Path) -> None:
    now = [1_750_080_000.0]
    seed_item = YTMTrack("vid_my_fav", "My Fav", "FavArtist", duration_ms=200_000)
    recent_item = YTMTrack("vid_played_yesterday", "Played Yesterday", "RecArtist", duration_ms=200_000)
    fresh_items = _make_ytm_batch("FreshRec", 8)
    radio_list = [seed_item, recent_item] + fresh_items

    cache = TrackCache(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    # Both seed_item (played today) and recent_item (played 2 days ago) are in play_history!
    cache.record_play_history(
        normalized_key=make_normalized_key(seed_item.title, seed_item.artist),
        track_name=seed_item.title,
        artist=seed_item.artist,
        duration_sec=200.0,
        listened_sec=200.0,
        completed=True,
        ytm_video_id=seed_item.video_id,
        synced_to_ytm=True,
        played_at=now[0] - 300.0,
    )
    cache.record_play_history(
        normalized_key=make_normalized_key(recent_item.title, recent_item.artist),
        track_name=recent_item.title,
        artist=recent_item.artist,
        duration_sec=200.0,
        listened_sec=190.0,
        completed=True,
        ytm_video_id=recent_item.video_id,
        synced_to_ytm=True,
        played_at=now[0] - 2 * 86400.0,
    )

    ytm = FakeYTMClient(radio_map={"vid_my_fav": radio_list})
    apple = FakeAppleMusicClient()
    music = FakeMusicController()
    cfg = AppConfig(config_dir=tmp_path, playlist_size=15)  # cooldown_days defaults strictly to 0!
    assert cfg.cooldown_days == 0

    engine = RadioEngine(
        config=cfg,
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        apple=apple,  # type: ignore[arg-type]
        music=music,
        standby_debouncer=ImmediateDebouncer(),
        executor=SyncExecutor(max_workers=1),
        match_executor=SyncExecutor(max_workers=1),
        wall_clock=lambda: now[0],
        notify_fn=lambda *_: True,
    )
    try:
        # 1. Default cooldown_days == 0 (OFF): NEVER filters recently played songs!
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "My Fav", "Artist": "FavArtist", "Total Time": 200000}
        )
        engine.start_radio_from_current_track().result()
        titles_cd0 = [e.title for e in engine.active_queue]
        assert "Played Yesterday" in titles_cd0
        assert titles_cd0[0] == "My Fav"

        # Verify Last radio match summary & Today telemetry summary
        summary = engine.get_last_radio_summary()
        assert summary == "Last radio: 10/15 matched (0 cached)"
        today_line = engine.get_today_telemetry_summary()
        assert today_line == "Today: 1 tracks • 3 min • YTM Sync ✓"

        # Verify Up Next (Next 5) slicing relative to current playing track in active queue
        # Current track is "My Fav" (index 0) -> Up Next should be indices 1..5!
        up_next_from_0 = [e.title for e in engine.get_up_next_preview(limit=5)]
        assert up_next_from_0 == titles_cd0[1:6]

        # Advance playback to index 3 -> Up Next shifts to indices 4..8!
        t3 = engine.active_queue[3]
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": t3.title, "Artist": t3.artist, "Total Time": 200000}
        )
        up_next_from_3 = [e.title for e in engine.get_up_next_preview(limit=5)]
        assert up_next_from_3 == titles_cd0[4:9]

        # 2. Enable cooldown_days == 5: filters "Played Yesterday", while preserving seed Track 1 ("My Fav")!
        engine.set_cooldown_days(5)
        engine.handle_player_notification(
            {"Player State": "Playing", "Name": "My Fav", "Artist": "FavArtist", "Total Time": 200000}
        )
        engine.refresh_radio().result()
        titles_cd5 = [e.title for e in engine.active_queue]
        assert titles_cd5[0] == "My Fav"  # Seed track 1 preserved!
        assert "Played Yesterday" not in titles_cd5  # Cooldown filtered!
        # All 9 tracks were already cached from the previous build!
        assert engine.get_last_radio_summary() == "Last radio: 9/15 matched (9 cached)"
    finally:
        engine.shutdown()

"""Tests for ListeningScrobbler: net duration, thresholds, reverse lookup cache, and offline retry queue."""

from __future__ import annotations

import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from apyt_music.cache import TrackCache
from apyt_music.models import AppleTrack, AuthError, TrackInfo, YTMTrack
from apyt_music.scrobbler import ListeningScrobbler


class SyncExecutor(ThreadPoolExecutor):
    """Synchronous executor for deterministic scrobbler tests."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        fut: Future[Any] = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except Exception as exc:
            fut.set_exception(exc)
        return fut


class StubScrobbleYTM:
    def __init__(self) -> None:
        self.search_calls: list[str] = []
        self.reported: list[tuple[str, float, float]] = []
        self.fail_transient: bool = False
        self.fail_auth: bool = False

    def search_song(self, track: TrackInfo, limit: int = 8) -> YTMTrack | None:
        self.search_calls.append(f"{track.artist} - {track.name}")
        if self.fail_auth:
            raise AuthError("ytm", "Expired YTM session", status_code=401)
        if self.fail_transient:
            raise ConnectionError("Temporary DNS failure")
        return YTMTrack(
            video_id=f"vid_{track.name.lower().replace(' ', '_')}",
            title=track.name,
            artist=track.artist,
            duration_ms=track.duration_ms or 200_000,
        )

    def report_listen(self, video_id: str, listened_sec: float, duration_sec: float, **kwargs) -> str:
        if self.fail_auth:
            raise AuthError("ytm", "Expired YTM session", status_code=403)
        if self.fail_transient:
            raise RuntimeError("YouTube Music stats/watchtime failed with HTTP 503")
        self.reported.append((video_id, round(listened_sec, 2), round(duration_sec, 2)))
        return "0123456789abcdef"


def _read_history_rows(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM play_history ORDER BY id ASC").fetchall()]
    finally:
        conn.close()


def test_net_listened_duration_excludes_paused_time_and_clamps_to_duration(tmp_path: Path) -> None:
    mono = [100.0]
    wall = [1_750_000_000.0]
    db_path = tmp_path / "cache.sqlite3"
    cache = TrackCache(db_path, clock=lambda: wall[0])
    ytm = StubScrobbleYTM()

    scrobbler = ListeningScrobbler(
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        executor=SyncExecutor(max_workers=1),
        monotonic_clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
        retry_spacing_sec=0.0,
    )
    try:
        # Start playing 180s song at t=100
        scrobbler.handle_playback_event(
            TrackInfo("Let It Happen", "Tame Impala", duration_ms=180_000, player_state="Playing")
        )

        # Play 40s -> Pause at t=140
        mono[0] = 140.0
        scrobbler.handle_playback_event(
            TrackInfo("Let It Happen", "Tame Impala", duration_ms=180_000, player_state="Paused")
        )

        # Stay paused for 300s (5 minutes!) -> Resume at t=440
        mono[0] = 440.0
        scrobbler.handle_playback_event(
            TrackInfo("Let It Happen", "Tame Impala", duration_ms=180_000, player_state="Playing")
        )

        # Play another 60s -> total net = 100s (>=50% of 180s) -> Stop at t=500
        mono[0] = 500.0
        scrobbler.handle_playback_event(TrackInfo("", "", player_state="Stopped"))

        assert ytm.reported == [("vid_let_it_happen", 100.0, 180.0)]
        rows = _read_history_rows(db_path)
        assert len(rows) == 1
        assert rows[0]["listened_sec"] == 100.0
        assert rows[0]["completed"] == 1
        assert rows[0]["skipped"] == 0
        assert rows[0]["synced_to_ytm"] == 1

        # Clamping test: playing longer than track duration clamps net_listened_sec <= duration_sec
        scrobbler.handle_playback_event(
            TrackInfo("Short Song", "Artist", duration_ms=100_000, player_state="Playing")
        )
        mono[0] += 250.0
        scrobbler.flush(wait=True)

        assert ytm.reported[-1] == ("vid_short_song", 100.0, 100.0)
    finally:
        cache.close()


def test_early_skip_partial_listen_and_long_track_120s_rule(tmp_path: Path) -> None:
    mono = [0.0]
    wall = [1_750_000_000.0]
    db_path = tmp_path / "cache.sqlite3"
    cache = TrackCache(db_path, clock=lambda: wall[0])
    ytm = StubScrobbleYTM()

    scrobbler = ListeningScrobbler(
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        executor=SyncExecutor(max_workers=1),
        monotonic_clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
    )
    try:
        # 1. Early skip (< 20s): 12s listen -> skipped=1, completed=0, NOT sent to YTM
        scrobbler.handle_playback_event(
            TrackInfo("Skipped Track", "Artist A", duration_ms=200_000, player_state="Playing")
        )
        mono[0] += 12.0

        # 2. Partial listen (25s on a 200s track: >=20s, <30s & <50%): skipped=0, completed=0, NOT sent to YTM
        scrobbler.handle_playback_event(
            TrackInfo("Partial Track", "Artist B", duration_ms=200_000, player_state="Playing")
        )
        mono[0] += 25.0

        # 3. Long progressive rock track (600s = 10 min) listened for 130s (<50%, but >=120s!) -> QUALIFIES!
        scrobbler.handle_playback_event(
            TrackInfo("Long Epic", "Pink Floyd", duration_ms=600_000, player_state="Playing")
        )
        mono[0] += 130.0
        scrobbler.flush(wait=True)

        assert ytm.reported == [("vid_long_epic", 130.0, 600.0)]
        rows = _read_history_rows(db_path)
        assert len(rows) == 3

        assert rows[0]["track_name"] == "Skipped Track"
        assert rows[0]["skipped"] == 1 and rows[0]["completed"] == 0 and rows[0]["synced_to_ytm"] == 0

        assert rows[1]["track_name"] == "Partial Track"
        assert rows[1]["skipped"] == 0 and rows[1]["completed"] == 0 and rows[1]["listened_sec"] == 25.0

        assert rows[2]["track_name"] == "Long Epic"
        assert rows[2]["skipped"] == 0 and rows[2]["completed"] == 1 and rows[2]["synced_to_ytm"] == 1
    finally:
        cache.close()


def test_reverse_lookup_zero_network_calls_on_queue_or_sqlite_hit(tmp_path: Path) -> None:
    mono = [0.0]
    wall = [1_750_000_000.0]
    cache = TrackCache(tmp_path / "cache.sqlite3", clock=lambda: wall[0])
    ytm = StubScrobbleYTM()

    # Pre-seed SQLite track_matches with a cached song
    cache.put_match(
        AppleTrack(
            catalog_id="am_1",
            title="Cached Song",
            artist="Daft Punk",
            duration_ms=200_000,
            ytm_video_id="ytm_cached_99",
            normalized_key="daft punk::cached song",
        ),
        storefront="tr",
    )

    queue_map = {"tame impala::queued song": "ytm_queued_42"}

    scrobbler = ListeningScrobbler(
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        executor=SyncExecutor(max_workers=1),
        radio_queue_lookup=queue_map.get,
        monotonic_clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
    )
    try:
        # 1. Queue hit -> 0 YTM searches
        assert (
            scrobbler.resolve_ytm_video_id(TrackInfo("Queued Song", "Tame Impala", player_state="Playing"))
            == "ytm_queued_42"
        )
        assert len(ytm.search_calls) == 0

        # 2. SQLite cache hit -> 0 YTM searches
        assert (
            scrobbler.resolve_ytm_video_id(TrackInfo("Cached Song", "Daft Punk", player_state="Playing"))
            == "ytm_cached_99"
        )
        assert len(ytm.search_calls) == 0

        # 3. Uncached external album song -> 1 YTM search, then stored in SQLite for future 0-call hits!
        vid1 = scrobbler.resolve_ytm_video_id(TrackInfo("External Song", "Yalın", player_state="Playing"))
        assert vid1 == "vid_external_song"
        assert len(ytm.search_calls) == 1

        vid2 = scrobbler.resolve_ytm_video_id(TrackInfo("External Song", "Yalın", player_state="Playing"))
        assert vid2 == "vid_external_song"
        assert len(ytm.search_calls) == 1  # Cached on second play!
    finally:
        cache.close()


def test_offline_pending_scrobbles_retry_spacing_and_max_retries(tmp_path: Path) -> None:
    mono = [0.0]
    wall = [1_750_000_000.0]
    slept: list[float] = []
    db_path = tmp_path / "cache.sqlite3"
    cache = TrackCache(db_path, clock=lambda: wall[0])
    ytm = StubScrobbleYTM()
    ytm.fail_transient = True

    scrobbler = ListeningScrobbler(
        cache=cache,
        ytm=ytm,  # type: ignore[arg-type]
        executor=SyncExecutor(max_workers=1),
        monotonic_clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
        sleep_fn=slept.append,
        retry_spacing_sec=1.5,
        initial_retry_delay_sec=10.0,
    )
    try:
        # Play two qualifying songs while offline -> both enqueued in pending_scrobbles
        scrobbler.handle_playback_event(
            TrackInfo("Offline One", "Artist 1", duration_ms=120_000, player_state="Playing")
        )
        mono[0] += 80.0
        scrobbler.handle_playback_event(
            TrackInfo("Offline Two", "Artist 2", duration_ms=120_000, player_state="Playing")
        )
        mono[0] += 90.0
        scrobbler.flush(wait=True)

        assert len(ytm.reported) == 0
        assert cache.pending_scrobbles_count() == 2

        # Advance wall clock past initial_retry_delay_sec and restore connectivity
        wall[0] += 20.0
        ytm.fail_transient = False

        flushed = scrobbler.flush_pending_scrobbles()
        assert flushed == 2
        assert cache.pending_scrobbles_count() == 0
        assert slept == [1.5]  # Gently spaced 2 retries by 1.5s
        assert [r[0] for r in ytm.reported] == ["vid_offline_one", "vid_offline_two"]

        rows = _read_history_rows(db_path)
        assert all(r["synced_to_ytm"] == 1 for r in rows)

        # Verify max_retries (5) drops permanently failing item
        ytm.fail_transient = True
        cache.enqueue_pending_scrobble(
            normalized_key="artist::stuck",
            track_name="Stuck",
            artist="Artist",
            ytm_video_id="vid_stuck",
            listened_sec=90.0,
            duration_sec=180.0,
        )
        for _ in range(5):
            scrobbler.flush_pending_scrobbles()
            wall[0] += 3600.0
        assert cache.pending_scrobbles_count() == 0
    finally:
        cache.close()

"""Tests for SQLite 30-day matched track cache and radio queue persistence."""

from pathlib import Path

from apyt_music.cache import TrackCache
from apyt_music.models import AppleTrack, RadioQueueEntry


def test_track_cache_hit_by_video_id_and_normalized_key(tmp_path: Path) -> None:
    now = [1_700_000_000.0]
    cache = TrackCache(tmp_path / "cache.sqlite3", ttl_days=30, clock=lambda: now[0])
    try:
        track = AppleTrack(
            catalog_id="1440857781",
            title="Instant Crush",
            artist="Daft Punk",
            duration_ms=337_000,
            ytm_video_id="a5uQMwRMHcs",
            normalized_key="daft punk::instant crush",
        )
        cache.put_match(track, storefront="tr")

        by_vid = cache.get_match(ytm_video_id="a5uQMwRMHcs", storefront="tr")
        assert by_vid is not None
        assert by_vid.catalog_id == "1440857781"

        by_key = cache.get_match(normalized_key="daft punk::instant crush", storefront="tr")
        assert by_key is not None
        assert by_key.catalog_id == "1440857781"

        # Different storefront should miss
        assert cache.get_match(ytm_video_id="a5uQMwRMHcs", storefront="us") is None
    finally:
        cache.close()


def test_track_cache_30_day_ttl_expiration(tmp_path: Path) -> None:
    now = [1_700_000_000.0]
    cache = TrackCache(tmp_path / "cache.sqlite3", ttl_days=30, clock=lambda: now[0])
    try:
        track = AppleTrack(
            catalog_id="999999",
            title="Around the World",
            artist="Daft Punk",
            duration_ms=429_000,
            ytm_video_id="K0HSD_i2DvA",
            normalized_key="daft punk::around the world",
        )
        cache.put_match(track, storefront="tr")

        # Day 29: still valid
        now[0] += 29 * 86400
        assert cache.get_match(ytm_video_id="K0HSD_i2DvA", storefront="tr") is not None

        # Day 31: expired & evicted
        now[0] += 2 * 86400
        assert cache.get_match(ytm_video_id="K0HSD_i2DvA", storefront="tr") is None
    finally:
        cache.close()


def test_purge_expired_removes_only_stale_rows(tmp_path: Path) -> None:
    now = [1_700_000_000.0]
    cache = TrackCache(tmp_path / "cache.sqlite3", ttl_days=30, clock=lambda: now[0])
    try:
        cache.put_match(
            AppleTrack(
                catalog_id="1",
                title="Old Song",
                artist="Artist",
                duration_ms=200_000,
                ytm_video_id="old_vid",
                normalized_key="artist::old song",
            ),
            storefront="tr",
        )
        now[0] += 20 * 86400
        cache.put_match(
            AppleTrack(
                catalog_id="2",
                title="Fresh Song",
                artist="Artist",
                duration_ms=200_000,
                ytm_video_id="new_vid",
                normalized_key="artist::fresh song",
            ),
            storefront="tr",
        )
        now[0] += 15 * 86400  # Old song is now 35 days old; fresh song is 15 days old

        removed = cache.purge_expired()
        assert removed == 1
        assert cache.get_match(ytm_video_id="old_vid", storefront="tr") is None
        assert cache.get_match(ytm_video_id="new_vid", storefront="tr") is not None
    finally:
        cache.close()


def test_radio_queue_replace_append_and_metadata(tmp_path: Path) -> None:
    cache = TrackCache(tmp_path / "cache.sqlite3")
    try:
        initial = [
            RadioQueueEntry(0, "c1", "v1", "Song 1", "Artist 1", "artist 1::song 1", 200_000),
            RadioQueueEntry(1, "c2", "v2", "Song 2", "Artist 2", "artist 2::song 2", 210_000),
        ]
        cache.replace_radio_queue(initial)
        loaded = cache.load_radio_queue()
        assert [e.apple_catalog_id for e in loaded] == ["c1", "c2"]

        extra = [
            RadioQueueEntry(0, "c3", "v3", "Song 3", "Artist 3", "artist 3::song 3", 195_000),
        ]
        full = cache.append_radio_queue(extra)
        assert [e.apple_catalog_id for e in full] == ["c1", "c2", "c3"]
        assert [e.position for e in full] == [0, 1, 2]

        cache.set_meta("playlist_id", "p.ABC123")
        assert cache.get_meta("playlist_id") == "p.ABC123"
    finally:
        cache.close()


def test_play_history_today_stats_blacklist_and_cooldown_queries(tmp_path: Path) -> None:
    now = [1_750_080_000.0]  # Mid-day timestamp
    cache = TrackCache(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    try:
        # Yesterday's completed listen (must NOT count in today's stats, DOES count in 2-day cooldown)
        cache.record_play_history(
            normalized_key="artist::yesterday song",
            track_name="Yesterday Song",
            artist="Artist",
            duration_sec=240.0,
            listened_sec=240.0,
            completed=True,
            skipped=False,
            ytm_video_id="vid_yesterday",
            synced_to_ytm=True,
            played_at=now[0] - 86400.0,
        )
        # Today: 2 qualifying listens (180s + 120s = 5 min) + 1 early skip (10s)
        cache.record_play_history(
            normalized_key="artist::today 1",
            track_name="Today 1",
            artist="Artist",
            duration_sec=180.0,
            listened_sec=180.0,
            completed=True,
            skipped=False,
            ytm_video_id="vid_t1",
            synced_to_ytm=True,
            played_at=now[0] - 600.0,
        )
        cache.record_play_history(
            normalized_key="artist::today 2",
            track_name="Today 2",
            artist="Artist",
            duration_sec=150.0,
            listened_sec=110.0,
            completed=True,
            skipped=False,
            ytm_video_id="vid_t2",
            synced_to_ytm=False,
            played_at=now[0] - 300.0,
        )
        cache.record_play_history(
            normalized_key="artist::skip",
            track_name="Skip",
            artist="Artist",
            duration_sec=200.0,
            listened_sec=10.0,
            completed=False,
            skipped=True,
            played_at=now[0] - 100.0,
        )
        cache.enqueue_pending_scrobble(
            normalized_key="artist::today 2",
            track_name="Today 2",
            artist="Artist",
            ytm_video_id="vid_t2",
            listened_sec=110.0,
            duration_sec=150.0,
        )

        tracks_count, total_minutes, pending_count = cache.get_today_stats()
        assert tracks_count == 2  # Skipped track excluded from tracks_count
        assert total_minutes == 5  # round((180 + 110 + 10) / 60) = 5
        assert pending_count == 1

        # Cooldown=0 (Default OFF) -> strictly empty!
        assert cache.get_recent_completed_keys(0) == (set(), set())

        # Cooldown=2 -> includes yesterday + today completed tracks
        keys_2d, vids_2d = cache.get_recent_completed_keys(2)
        assert keys_2d == {"artist::yesterday song", "artist::today 1", "artist::today 2"}
        assert vids_2d == {"vid_yesterday", "vid_t1", "vid_t2"}

        # Blacklist CRUD
        cache.add_blacklist(
            normalized_key="bad artist::bad song",
            ytm_video_id="vid_bad_1",
            title="Bad Song",
            artist="Bad Artist",
        )
        assert cache.blacklist_count() == 1
        assert cache.is_blacklisted(ytm_video_id="vid_bad_1") is True
        assert cache.is_blacklisted(normalized_key="bad artist::bad song") is True
        assert cache.is_blacklisted(normalized_key="good artist::good song") is False
        assert cache.get_blacklisted_keys() == {"bad artist::bad song"}
        assert cache.get_blacklisted_video_ids() == {"vid_bad_1"}
        assert cache.clear_blacklist() == 1
        assert cache.blacklist_count() == 0

        # Reverse YTM match preserves existing Apple catalog ID
        cache.put_match(
            AppleTrack("am_555", "Song X", "Artist X", duration_ms=200_000, normalized_key="artist x::song x"),
            storefront="tr",
        )
        cache.put_reverse_ytm_match(
            normalized_key="artist x::song x",
            ytm_video_id="vid_x_resolved",
            storefront="tr",
        )
        assert cache.get_ytm_video_id(normalized_key="artist x::song x", storefront="tr") == "vid_x_resolved"
        preserved = cache.get_match(normalized_key="artist x::song x", storefront="tr")
        assert preserved is not None and preserved.catalog_id == "am_555"
    finally:
        cache.close()


def test_blacklist_list_and_individual_removal(tmp_path: Path) -> None:
    now = [1_750_100_000.0]
    cache = TrackCache(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    try:
        cache.add_blacklist(
            normalized_key="artist a::song a",
            ytm_video_id="vid_a",
            title="Song A",
            artist="Artist A",
        )
        now[0] += 10.0
        cache.add_blacklist(
            normalized_key="artist b::song b",
            ytm_video_id="vid_b",
            title="Song B",
            artist="Artist B",
        )

        items = cache.list_blacklist()
        assert len(items) == 2
        # Ordered newest-first
        assert items[0].display_label() == "Artist B — Song B"
        assert items[1].display_label() == "Artist A — Song A"

        # Remove individual item by ID
        assert cache.remove_blacklist(items[0].id) is True
        assert cache.remove_blacklist(items[0].id) is False
        assert cache.is_blacklisted(ytm_video_id="vid_b") is False
        assert cache.is_blacklisted(ytm_video_id="vid_a") is True

        # Remove by normalized_key
        assert cache.remove_blacklist_by_key("artist a::song a") is True
        assert cache.list_blacklist() == []
    finally:
        cache.close()

"""SQLite persistence for 30-day track cache, radio queue, listening history, pending scrobbles, and blacklist."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

from apyt_music.models import AppleTrack, BlacklistEntry, PendingScrobble, RadioQueueEntry


class TrackCache:
    """Thread-safe SQLite store (WAL mode) for track matching, radio state, and Phase 3 telemetry."""

    def __init__(
        self,
        db_path: Path | str,
        ttl_days: int = 30,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db_path = Path(db_path)
        self._ttl_seconds = float(ttl_days) * 86400.0
        self._clock = clock
        self._lock = threading.RLock()

        if str(db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS track_matches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ytm_video_id TEXT NOT NULL DEFAULT '',
                    normalized_key TEXT NOT NULL,
                    storefront TEXT NOT NULL DEFAULT 'tr',
                    apple_catalog_id TEXT NOT NULL,
                    apple_title TEXT NOT NULL DEFAULT '',
                    apple_artist TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_track_matches_key_sf
                    ON track_matches(normalized_key, storefront);

                CREATE INDEX IF NOT EXISTS idx_track_matches_vid_sf
                    ON track_matches(ytm_video_id, storefront);

                CREATE TABLE IF NOT EXISTS radio_queue (
                    position INTEGER PRIMARY KEY,
                    apple_catalog_id TEXT NOT NULL,
                    ytm_video_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    normalized_key TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    added_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS play_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    normalized_key TEXT NOT NULL,
                    track_name TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    album TEXT NOT NULL DEFAULT '',
                    duration_sec REAL NOT NULL DEFAULT 0,
                    listened_sec REAL NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0,
                    ytm_video_id TEXT NOT NULL DEFAULT '',
                    synced_to_ytm INTEGER NOT NULL DEFAULT 0,
                    played_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_play_history_played_at
                    ON play_history(played_at);

                CREATE INDEX IF NOT EXISTS idx_play_history_key_played
                    ON play_history(normalized_key, completed, played_at);

                CREATE TABLE IF NOT EXISTS pending_scrobbles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    history_id INTEGER,
                    normalized_key TEXT NOT NULL,
                    track_name TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    album TEXT NOT NULL DEFAULT '',
                    ytm_video_id TEXT NOT NULL DEFAULT '',
                    listened_sec REAL NOT NULL,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    played_at REAL NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_pending_scrobbles_next_retry
                    ON pending_scrobbles(next_retry_at);

                CREATE TABLE IF NOT EXISTS blacklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ytm_video_id TEXT NOT NULL DEFAULT '',
                    normalized_key TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL DEFAULT '',
                    artist TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_blacklist_vid
                    ON blacklist(ytm_video_id);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Matched track cache (30-day TTL, forward & reverse lookups)
    # ------------------------------------------------------------------

    def get_match(
        self,
        *,
        ytm_video_id: str = "",
        normalized_key: str = "",
        storefront: str = "tr",
    ) -> AppleTrack | None:
        """Retrieve a non-expired cached Apple Music match (requires non-empty apple_catalog_id)."""
        now = self._clock()
        cutoff = now - self._ttl_seconds
        sf = storefront.lower()

        with self._lock:
            row = None
            if ytm_video_id:
                row = self._conn.execute(
                    """
                    SELECT * FROM track_matches
                    WHERE ytm_video_id = ? AND storefront = ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (ytm_video_id, sf),
                ).fetchone()

            if row is None and normalized_key:
                row = self._conn.execute(
                    """
                    SELECT * FROM track_matches
                    WHERE normalized_key = ? AND storefront = ?
                    LIMIT 1
                    """,
                    (normalized_key, sf),
                ).fetchone()

            if row is None:
                return None

            if float(row["updated_at"]) < cutoff:
                self._conn.execute("DELETE FROM track_matches WHERE id = ?", (row["id"],))
                self._conn.commit()
                return None

            catalog_id = str(row["apple_catalog_id"]).strip()
            if not catalog_id:
                return None

            return AppleTrack(
                catalog_id=catalog_id,
                title=str(row["apple_title"]),
                artist=str(row["apple_artist"]),
                duration_ms=int(row["duration_ms"]),
                ytm_video_id=str(row["ytm_video_id"]),
                normalized_key=str(row["normalized_key"]),
                score=1.0,
            )

    def get_ytm_video_id(self, *, normalized_key: str, storefront: str = "tr") -> str | None:
        """Reverse-lookup a non-expired YTM videoId for a normalized track key."""
        if not normalized_key:
            return None
        now = self._clock()
        cutoff = now - self._ttl_seconds
        sf = storefront.lower()

        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, ytm_video_id, updated_at FROM track_matches
                WHERE normalized_key = ? AND storefront = ?
                LIMIT 1
                """,
                (normalized_key, sf),
            ).fetchone()

            if row is None:
                return None

            if float(row["updated_at"]) < cutoff:
                self._conn.execute("DELETE FROM track_matches WHERE id = ?", (row["id"],))
                self._conn.commit()
                return None

            vid = str(row["ytm_video_id"]).strip()
            return vid or None

    def put_match(self, track: AppleTrack, storefront: str = "tr") -> None:
        """Insert or update a matched Apple Music track entry with current timestamp."""
        now = self._clock()
        sf = storefront.lower()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO track_matches (
                    ytm_video_id, normalized_key, storefront,
                    apple_catalog_id, apple_title, apple_artist,
                    duration_ms, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(normalized_key, storefront) DO UPDATE SET
                    ytm_video_id = CASE
                        WHEN excluded.ytm_video_id != '' THEN excluded.ytm_video_id
                        ELSE track_matches.ytm_video_id
                    END,
                    apple_catalog_id = CASE
                        WHEN excluded.apple_catalog_id != '' THEN excluded.apple_catalog_id
                        ELSE track_matches.apple_catalog_id
                    END,
                    apple_title = CASE
                        WHEN excluded.apple_title != '' THEN excluded.apple_title
                        ELSE track_matches.apple_title
                    END,
                    apple_artist = CASE
                        WHEN excluded.apple_artist != '' THEN excluded.apple_artist
                        ELSE track_matches.apple_artist
                    END,
                    duration_ms = CASE
                        WHEN excluded.duration_ms > 0 THEN excluded.duration_ms
                        ELSE track_matches.duration_ms
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    track.ytm_video_id,
                    track.normalized_key,
                    sf,
                    track.catalog_id,
                    track.title,
                    track.artist,
                    track.duration_ms,
                    now,
                ),
            )
            self._conn.commit()

    def put_reverse_ytm_match(
        self,
        *,
        normalized_key: str,
        ytm_video_id: str,
        title: str = "",
        artist: str = "",
        duration_ms: int = 0,
        storefront: str = "tr",
    ) -> None:
        """Cache a reverse Apple Music -> YTM videoId mapping without overwriting any Apple catalog ID."""
        if not normalized_key or not ytm_video_id:
            return
        self.put_match(
            AppleTrack(
                catalog_id="",
                title=title,
                artist=artist,
                duration_ms=duration_ms,
                ytm_video_id=ytm_video_id,
                normalized_key=normalized_key,
            ),
            storefront=storefront,
        )

    def purge_expired(self) -> int:
        """Delete all cached track matches older than TTL. Returns count removed."""
        cutoff = self._clock() - self._ttl_seconds
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM track_matches WHERE updated_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------
    # Active radio queue persistence
    # ------------------------------------------------------------------

    def load_radio_queue(self) -> list[RadioQueueEntry]:
        """Load the persisted active radio playlist queue ordered by position."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM radio_queue ORDER BY position ASC"
            ).fetchall()
            return [
                RadioQueueEntry(
                    position=int(r["position"]),
                    apple_catalog_id=str(r["apple_catalog_id"]),
                    ytm_video_id=str(r["ytm_video_id"]),
                    title=str(r["title"]),
                    artist=str(r["artist"]),
                    normalized_key=str(r["normalized_key"]),
                    duration_ms=int(r["duration_ms"]),
                )
                for r in rows
            ]

    def replace_radio_queue(self, entries: list[RadioQueueEntry]) -> None:
        """Atomically replace the stored radio queue."""
        now = self._clock()
        with self._lock:
            self._conn.execute("DELETE FROM radio_queue")
            self._conn.executemany(
                """
                INSERT INTO radio_queue (
                    position, apple_catalog_id, ytm_video_id,
                    title, artist, normalized_key, duration_ms, added_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        idx,
                        e.apple_catalog_id,
                        e.ytm_video_id,
                        e.title,
                        e.artist,
                        e.normalized_key,
                        e.duration_ms,
                        now,
                    )
                    for idx, e in enumerate(entries)
                ],
            )
            self._conn.commit()

    def append_radio_queue(self, entries: list[RadioQueueEntry]) -> list[RadioQueueEntry]:
        """Append new entries to the stored radio queue and return the full queue."""
        if not entries:
            return self.load_radio_queue()

        now = self._clock()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS max_pos FROM radio_queue"
            ).fetchone()
            start_pos = int(row["max_pos"]) + 1
            self._conn.executemany(
                """
                INSERT INTO radio_queue (
                    position, apple_catalog_id, ytm_video_id,
                    title, artist, normalized_key, duration_ms, added_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        start_pos + offset,
                        e.apple_catalog_id,
                        e.ytm_video_id,
                        e.title,
                        e.artist,
                        e.normalized_key,
                        e.duration_ms,
                        now,
                    )
                    for offset, e in enumerate(entries)
                ],
            )
            self._conn.commit()
            return self.load_radio_queue()

    def clear_radio_queue(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM radio_queue")
            self._conn.commit()

    # ------------------------------------------------------------------
    # Play history, daily telemetry stats, and optional cooldown queries
    # ------------------------------------------------------------------

    def record_play_history(
        self,
        *,
        normalized_key: str,
        track_name: str,
        artist: str,
        album: str = "",
        duration_sec: float = 0.0,
        listened_sec: float = 0.0,
        completed: bool = False,
        skipped: bool = False,
        ytm_video_id: str = "",
        synced_to_ytm: bool = False,
        played_at: float | None = None,
    ) -> int:
        """Insert a finalized listening session row and return its row id."""
        ts = self._clock() if played_at is None else float(played_at)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO play_history (
                    normalized_key, track_name, artist, album,
                    duration_sec, listened_sec, completed, skipped,
                    ytm_video_id, synced_to_ytm, played_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_key,
                    track_name,
                    artist,
                    album,
                    float(duration_sec),
                    float(listened_sec),
                    1 if completed else 0,
                    1 if skipped else 0,
                    ytm_video_id,
                    1 if synced_to_ytm else 0,
                    ts,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def mark_play_history_synced(self, history_id: int, ytm_video_id: str = "") -> None:
        """Mark a play_history row as successfully synced to YouTube Music."""
        with self._lock:
            if ytm_video_id:
                self._conn.execute(
                    "UPDATE play_history SET synced_to_ytm = 1, ytm_video_id = ? WHERE id = ?",
                    (ytm_video_id, history_id),
                )
            else:
                self._conn.execute(
                    "UPDATE play_history SET synced_to_ytm = 1 WHERE id = ?",
                    (history_id,),
                )
            self._conn.commit()

    def get_today_stats(self) -> tuple[int, int, int]:
        """Return (tracks_count, total_minutes, pending_count) for the local calendar day."""
        now = self._clock()
        lt = time.localtime(now)
        day_start = time.mktime(
            (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst)
        )
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN skipped = 0 THEN 1 ELSE 0 END), 0) AS tracks_count,
                    COALESCE(SUM(listened_sec), 0.0) AS total_sec
                FROM play_history
                WHERE played_at >= ?
                """,
                (day_start,),
            ).fetchone()
            pending_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM pending_scrobbles"
            ).fetchone()

            tracks_count = int(row["tracks_count"]) if row is not None else 0
            total_sec = float(row["total_sec"]) if row is not None else 0.0
            total_minutes = int(round(total_sec / 60.0))
            pending_count = int(pending_row["cnt"]) if pending_row is not None else 0
            return tracks_count, total_minutes, pending_count

    def get_recent_completed_keys(self, cooldown_days: int) -> tuple[set[str], set[str]]:
        """Return (normalized_keys, ytm_video_ids) with completed/synced plays within cooldown_days.

        Strictly returns empty sets when cooldown_days <= 0 (default OFF).
        """
        if cooldown_days <= 0:
            return set(), set()

        cutoff = self._clock() - (float(cooldown_days) * 86400.0)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT normalized_key, ytm_video_id
                FROM play_history
                WHERE played_at >= ? AND (completed = 1 OR synced_to_ytm = 1)
                """,
                (cutoff,),
            ).fetchall()

        keys: set[str] = set()
        vids: set[str] = set()
        for r in rows:
            nk = str(r["normalized_key"]).strip()
            vid = str(r["ytm_video_id"]).strip()
            if nk:
                keys.add(nk)
            if vid:
                vids.add(vid)
        return keys, vids

    # ------------------------------------------------------------------
    # Offline pending scrobbles retry queue
    # ------------------------------------------------------------------

    def enqueue_pending_scrobble(
        self,
        *,
        normalized_key: str,
        track_name: str,
        artist: str,
        listened_sec: float,
        duration_sec: float = 0.0,
        album: str = "",
        ytm_video_id: str = "",
        history_id: int | None = None,
        played_at: float | None = None,
        next_retry_at: float | None = None,
    ) -> int:
        now = self._clock()
        played_ts = now if played_at is None else float(played_at)
        retry_ts = now if next_retry_at is None else float(next_retry_at)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO pending_scrobbles (
                    history_id, normalized_key, track_name, artist, album,
                    ytm_video_id, listened_sec, duration_sec, played_at,
                    retry_count, next_retry_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    history_id,
                    normalized_key,
                    track_name,
                    artist,
                    album,
                    ytm_video_id,
                    float(listened_sec),
                    float(duration_sec),
                    played_ts,
                    retry_ts,
                    now,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def get_due_pending_scrobbles(
        self,
        *,
        max_retries: int = 5,
        max_age_days: int = 7,
        limit: int = 20,
    ) -> list[PendingScrobble]:
        """Prune expired/exhausted pending scrobbles and return items due for retry."""
        now = self._clock()
        age_cutoff = now - (float(max_age_days) * 86400.0)
        with self._lock:
            self._conn.execute(
                "DELETE FROM pending_scrobbles WHERE created_at < ? OR retry_count >= ?",
                (age_cutoff, max_retries),
            )
            self._conn.commit()

            rows = self._conn.execute(
                """
                SELECT * FROM pending_scrobbles
                WHERE next_retry_at <= ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()

        return [
            PendingScrobble(
                id=int(r["id"]),
                history_id=int(r["history_id"]) if r["history_id"] is not None else None,
                normalized_key=str(r["normalized_key"]),
                track_name=str(r["track_name"]),
                artist=str(r["artist"]),
                album=str(r["album"]),
                ytm_video_id=str(r["ytm_video_id"]),
                listened_sec=float(r["listened_sec"]),
                duration_sec=float(r["duration_sec"]),
                played_at=float(r["played_at"]),
                retry_count=int(r["retry_count"]),
                next_retry_at=float(r["next_retry_at"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def remove_pending_scrobble(self, scrobble_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_scrobbles WHERE id = ?", (scrobble_id,))
            self._conn.commit()

    def record_pending_scrobble_failure(
        self,
        scrobble_id: int,
        *,
        ytm_video_id: str = "",
        backoff_seconds: float = 30.0,
        max_retries: int = 5,
    ) -> None:
        """Increment retry_count (or drop if >= max_retries) after a transient failure."""
        now = self._clock()
        with self._lock:
            row = self._conn.execute(
                "SELECT retry_count FROM pending_scrobbles WHERE id = ?",
                (scrobble_id,),
            ).fetchone()
            if row is None:
                return
            new_count = int(row["retry_count"]) + 1
            if new_count >= max_retries:
                self._conn.execute("DELETE FROM pending_scrobbles WHERE id = ?", (scrobble_id,))
            else:
                next_ts = now + max(1.0, float(backoff_seconds))
                if ytm_video_id:
                    self._conn.execute(
                        """
                        UPDATE pending_scrobbles
                        SET retry_count = ?, next_retry_at = ?, ytm_video_id = ?
                        WHERE id = ?
                        """,
                        (new_count, next_ts, ytm_video_id, scrobble_id),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE pending_scrobbles
                        SET retry_count = ?, next_retry_at = ?
                        WHERE id = ?
                        """,
                        (new_count, next_ts, scrobble_id),
                    )
            self._conn.commit()

    def pending_scrobbles_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM pending_scrobbles").fetchone()
            return int(row["cnt"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Permanent track blacklist
    # ------------------------------------------------------------------

    def add_blacklist(
        self,
        *,
        normalized_key: str,
        ytm_video_id: str = "",
        title: str = "",
        artist: str = "",
    ) -> None:
        """Permanently block a track from future radio recommendations."""
        if not normalized_key:
            return
        now = self._clock()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO blacklist (ytm_video_id, normalized_key, title, artist, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(normalized_key) DO UPDATE SET
                    ytm_video_id = CASE
                        WHEN excluded.ytm_video_id != '' THEN excluded.ytm_video_id
                        ELSE blacklist.ytm_video_id
                    END,
                    title = CASE
                        WHEN excluded.title != '' THEN excluded.title
                        ELSE blacklist.title
                    END,
                    artist = CASE
                        WHEN excluded.artist != '' THEN excluded.artist
                        ELSE blacklist.artist
                    END
                """,
                (ytm_video_id.strip(), normalized_key, title.strip(), artist.strip(), now),
            )
            self._conn.commit()

    def is_blacklisted(self, *, ytm_video_id: str = "", normalized_key: str = "") -> bool:
        vid = ytm_video_id.strip()
        key = normalized_key.strip()
        with self._lock:
            if vid:
                row = self._conn.execute(
                    "SELECT 1 FROM blacklist WHERE ytm_video_id = ? LIMIT 1",
                    (vid,),
                ).fetchone()
                if row is not None:
                    return True
            if key:
                row = self._conn.execute(
                    "SELECT 1 FROM blacklist WHERE normalized_key = ? LIMIT 1",
                    (key,),
                ).fetchone()
                if row is not None:
                    return True
        return False

    def get_blacklisted_keys(self) -> set[str]:
        """Return all blacklisted normalized track keys."""
        with self._lock:
            rows = self._conn.execute("SELECT normalized_key FROM blacklist").fetchall()
            return {str(r["normalized_key"]) for r in rows if r["normalized_key"]}

    def get_blacklisted_video_ids(self) -> set[str]:
        """Return all non-empty blacklisted YouTube Music videoIds."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ytm_video_id FROM blacklist WHERE ytm_video_id != ''"
            ).fetchall()
            return {str(r["ytm_video_id"]) for r in rows if r["ytm_video_id"]}

    def clear_blacklist(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM blacklist")
            self._conn.commit()
            return cur.rowcount

    def list_blacklist(self) -> list[BlacklistEntry]:
        """Return all blacklisted tracks ordered newest-first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM blacklist ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [
            BlacklistEntry(
                id=int(r["id"]),
                ytm_video_id=str(r["ytm_video_id"]),
                normalized_key=str(r["normalized_key"]),
                title=str(r["title"]),
                artist=str(r["artist"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def remove_blacklist(self, entry_id: int) -> bool:
        """Delete a single blacklist entry by primary key id."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM blacklist WHERE id = ?", (int(entry_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def remove_blacklist_by_key(self, normalized_key: str) -> bool:
        """Delete a single blacklist entry by normalized track key."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM blacklist WHERE normalized_key = ?",
                (normalized_key.strip(),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def blacklist_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM blacklist").fetchone()
            return int(row["cnt"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Key-value metadata (e.g., library playlist_id)
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        now = self._clock()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO metadata (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            self._conn.commit()

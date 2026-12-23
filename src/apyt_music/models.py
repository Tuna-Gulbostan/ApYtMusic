"""Domain models and shared types for ApYtMusic."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

VALID_PLAYLIST_SIZES: tuple[int, int] = (15, 40)
VALID_COOLDOWN_DAYS: tuple[int, int, int] = (0, 2, 5)


class ResumeMode(str, Enum):
    """Behavior when transitioning playback into YTM Live Radio."""

    SMART_SEEK = "smart_seek"
    PAUSE_AND_START_FRESH = "pause_and_start_fresh"


class AppStatus(str, Enum):
    """Menu bar status indicator values."""

    IDLE = "Idle"
    PREWARMING = "Pre-warming…"
    UPDATING = "Updating Radio"
    READY_STANDBY = "Ready (Hot-Standby)"
    PAUSED = "Paused"
    AUTH_ERROR = "Auth Error"


class AuthError(Exception):
    """Raised when YouTube Music or Apple Music rejects credentials (401/403)."""

    def __init__(self, service: str, message: str, status_code: int | None = None) -> None:
        self.service = service
        self.status_code = status_code
        self.message = message
        super().__init__(
            f"[{service}] {message} (HTTP {status_code})" if status_code else f"[{service}] {message}"
        )


@dataclass(frozen=True, slots=True)
class TrackInfo:
    """Track metadata parsed from com.apple.Music.playerInfo or Music.app."""

    name: str
    artist: str
    album: str = ""
    duration_ms: int = 0
    player_state: str = ""

    @property
    def is_playing(self) -> bool:
        return self.player_state == "Playing"

    @property
    def is_valid(self) -> bool:
        return bool(self.name.strip())

    def identity_tuple(self) -> tuple[str, str, str, int]:
        return (
            self.name.strip().lower(),
            self.artist.strip().lower(),
            self.album.strip().lower(),
            self.duration_ms,
        )


@dataclass(frozen=True, slots=True)
class YTMTrack:
    """Song metadata returned by YouTube Music."""

    video_id: str
    title: str
    artist: str
    album: str = ""
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class AppleTrack:
    """Matched Apple Music catalog song."""

    catalog_id: str
    title: str
    artist: str
    album: str = ""
    duration_ms: int = 0
    ytm_video_id: str = ""
    normalized_key: str = ""
    score: float = 0.0


@dataclass(frozen=True, slots=True)
class RadioQueueEntry:
    """Entry stored in the active YTM Live Radio playlist queue."""

    position: int
    apple_catalog_id: str
    ytm_video_id: str
    title: str
    artist: str
    normalized_key: str
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class RadioMatchStats:
    """Summary of the most recent radio build's catalog match & cache hit rate."""

    matched_count: int
    requested_size: int
    cached_count: int

    def format_summary(self) -> str:
        return f"Last radio: {self.matched_count}/{self.requested_size} matched ({self.cached_count} cached)"


@dataclass(frozen=True, slots=True)
class PendingScrobble:
    """Queued YTM playback + watchtime telemetry entry awaiting retry."""

    id: int
    history_id: int | None
    normalized_key: str
    track_name: str
    artist: str
    album: str
    ytm_video_id: str
    listened_sec: float
    duration_sec: float
    played_at: float
    retry_count: int
    next_retry_at: float
    created_at: float


@dataclass(frozen=True, slots=True)
class BlacklistEntry:
    """Permanently blocked track stored in SQLite blacklist."""

    id: int
    ytm_video_id: str
    normalized_key: str
    title: str
    artist: str
    created_at: float

    def display_label(self) -> str:
        if self.artist and self.title:
            return f"{self.artist} — {self.title}"
        return self.title or self.artist or self.normalized_key

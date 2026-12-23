"""Minimal on-demand AppleScript bridge for Music.app playback, Smart Resume, and sync verification.

NOTE: Never called in an idle polling loop. Used strictly for:
  1. Post-update bounded iCloud sync verification (<= 10.0s total).
  2. Native playback launch (`play user playlist`) with shuffle disabled so AutoMix engages.
  3. Smart Resume buffering wait + position seek (<= 2.5s bounded during transition).
  4. On-demand pause (for `pause_and_start_fresh` mode) and current-track fallback.
  5. Optional fallback track clearing if Apple Music API PUT/DELETE is rejected.
"""

from __future__ import annotations

import logging
import subprocess
import time
from typing import Callable, Sequence

from apyt_music.matcher import normalize_title, parse_duration_to_ms
from apyt_music.models import ResumeMode, TrackInfo

logger = logging.getLogger(__name__)

_FIELD_SEP = "\x1f"

# Tightened post-write iCloud sync schedule (sums to 10.0s, hard-capped by max_wait_seconds).
SYNC_BACKOFF_SCHEDULE: tuple[float, ...] = (0.25, 0.30, 0.40, 0.50, 0.75, 1.0, 1.5, 2.0, 3.3)

_SMART_SEEK_POLL_INTERVAL = 0.15
_SMART_SEEK_MAX_BUFFER_WAIT = 2.5
_SMART_SEEK_VERIFY_DELAY = 0.15
_SMART_SEEK_RETRY_DELAY = 0.25
_SMART_SEEK_DRIFT_TOLERANCE = 1.5


def _titles_match(a: str, b: str) -> bool:
    na = normalize_title(a)
    nb = normalize_title(b)
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


def _parse_as_float(raw: str) -> float:
    try:
        return float(raw.strip().replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _normalize_player_state(raw: str) -> str:
    state_map = {"playing": "Playing", "paused": "Paused", "stopped": "Stopped"}
    cleaned = raw.strip().lower()
    return state_map.get(cleaned, raw.strip())


class MusicController:
    """Minimal interface to native macOS Music.app via osascript."""

    def _run_applescript(self, script: str, *args: str, timeout: float = 5.0) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                ["osascript", "-e", script, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0:
                logger.debug("osascript exited %d: %s", proc.returncode, proc.stderr.strip())
                return False, proc.stderr.strip()
            return True, proc.stdout.strip()
        except Exception as exc:
            logger.debug("osascript error: %s", exc)
            return False, str(exc)

    def get_current_track(self) -> TrackInfo | None:
        """One-shot read of the currently playing track (used only when no notification was seen)."""
        script = (
            "set sep to character id 31\n"
            'if application "Music" is not running then return ""\n'
            'tell application "Music"\n'
            "  set pState to player state as string\n"
            "  try\n"
            "    set t to current track\n"
            "    return pState & sep & (name of t) & sep & (artist of t) & sep & (album of t) & sep & ((duration of t) as string)\n"
            "  on error\n"
            '    return ""\n'
            "  end try\n"
            "end tell"
        )
        ok, output = self._run_applescript(script)
        if not ok or not output:
            return None

        parts = output.split(_FIELD_SEP)
        if len(parts) < 5:
            return None

        state_raw, name, artist, album, dur_raw = parts[:5]
        player_state = _normalize_player_state(state_raw)
        dur_sec = _parse_as_float(dur_raw)
        dur_ms = int(dur_sec * 1000) if dur_sec > 0 else parse_duration_to_ms(dur_raw)

        return TrackInfo(
            name=name.strip(),
            artist=artist.strip(),
            album=album.strip(),
            duration_ms=dur_ms,
            player_state=player_state,
        )

    def get_playback_snapshot(self) -> tuple[str, str, float, float]:
        """Return (player_state, track_name, player_position_sec, track_duration_sec)."""
        script = (
            "set sep to character id 31\n"
            'if application "Music" is not running then return ""\n'
            'tell application "Music"\n'
            "  set pState to player state as string\n"
            "  try\n"
            "    set t to current track\n"
            "    set tName to name of t\n"
            "    set tDur to duration of t\n"
            "  on error\n"
            '    set tName to ""\n'
            "    set tDur to 0\n"
            "  end try\n"
            "  try\n"
            "    set pPos to player position\n"
            "  on error\n"
            "    set pPos to 0\n"
            "  end try\n"
            "  return pState & sep & tName & sep & (pPos as string) & sep & (tDur as string)\n"
            "end tell"
        )
        ok, out = self._run_applescript(script)
        if not ok or not out:
            return "Stopped", "", 0.0, 0.0

        parts = out.split(_FIELD_SEP)
        if len(parts) < 4:
            return "Stopped", "", 0.0, 0.0

        return (
            _normalize_player_state(parts[0]),
            parts[1].strip(),
            max(0.0, _parse_as_float(parts[2])),
            max(0.0, _parse_as_float(parts[3])),
        )

    def pause_playback(self) -> bool:
        """Pause Music.app playback immediately (used by pause_and_start_fresh mode)."""
        script = (
            'if application "Music" is running then\n'
            '  tell application "Music"\n'
            "    if player state is playing then pause\n"
            "  end tell\n"
            "end if"
        )
        ok, _ = self._run_applescript(script)
        return ok

    def next_track(self) -> bool:
        """Skip immediately to the next track in Music.app."""
        script = (
            'if application "Music" is running then\n'
            '  tell application "Music"\n'
            "    next track\n"
            "  end tell\n"
            "end if"
        )
        ok, _ = self._run_applescript(script)
        return ok

    def set_player_position(self, position_sec: float) -> bool:
        """Seek Music.app to position_sec using locale-safe integer milliseconds."""
        pos_ms = max(0, int(round(position_sec * 1000.0)))
        script = (
            "on run argv\n"
            "  set posMs to (item 1 of argv) as integer\n"
            '  tell application "Music"\n'
            "    set player position to (posMs / 1000.0)\n"
            "  end tell\n"
            "end run"
        )
        ok, _ = self._run_applescript(script, str(pos_ms))
        return ok

    def start_playlist_raw(self, playlist_name: str) -> bool:
        """Disable shuffle and start native playback of the entire playlist."""
        script = (
            "on run argv\n"
            "  set plName to item 1 of argv\n"
            '  tell application "Music"\n'
            "    set shuffle enabled to false\n"
            "    play user playlist plName\n"
            "  end tell\n"
            "end run"
        )
        ok, _ = self._run_applescript(script, playlist_name)
        return ok

    def clear_playlist_tracks(self, playlist_name: str) -> bool:
        """Delete existing tracks from a local Music.app user playlist (API fallback)."""
        script = (
            "on run argv\n"
            "  set plName to item 1 of argv\n"
            '  tell application "Music"\n'
            "    if exists user playlist plName then\n"
            "      delete every track of user playlist plName\n"
            '      return "OK"\n'
            "    end if\n"
            '    return "MISSING"\n'
            "  end tell\n"
            "end run"
        )
        ok, out = self._run_applescript(script, playlist_name)
        return ok and out in ("OK", "MISSING")

    def inspect_playlist(self, playlist_name: str) -> tuple[bool, int, str]:
        """Return (exists, track_count, first_track_name) for a local Music.app user playlist."""
        script = (
            "on run argv\n"
            "  set plName to item 1 of argv\n"
            "  set sep to character id 31\n"
            '  tell application "Music"\n'
            "    if not (exists user playlist plName) then\n"
            '      return "0" & sep & "0" & sep & ""\n'
            "    end if\n"
            "    set pl to user playlist plName\n"
            "    set cnt to count of tracks of pl\n"
            '    set firstName to ""\n'
            "    if cnt > 0 then\n"
            "      set firstName to name of track 1 of pl\n"
            "    end if\n"
            '    return "1" & sep & (cnt as string) & sep & firstName\n'
            "  end tell\n"
            "end run"
        )
        ok, out = self._run_applescript(script, playlist_name)
        if not ok or not out:
            return False, 0, ""

        parts = out.split(_FIELD_SEP)
        if len(parts) < 3:
            return False, 0, ""
        exists = parts[0].strip() == "1"
        try:
            count = int(parts[1].strip())
        except ValueError:
            count = 0
        return exists, count, parts[2].strip()

    def nudge_icloud_sync(self, playlist_name: str, marker: str = "") -> bool:
        """Update local playlist description to force an immediate Music.app iCloud sync cycle."""
        desc = marker or f"Personalized YouTube Music radio managed by ApYtMusic ({int(time.time())})"
        script = (
            "on run argv\n"
            "  set plName to item 1 of argv\n"
            "  set newDesc to item 2 of argv\n"
            '  if application "Music" is not running then return "NOT_RUNNING"\n'
            '  tell application "Music"\n'
            "    if exists user playlist plName then\n"
            "      set description of user playlist plName to newDesc\n"
            '      return "OK"\n'
            "    end if\n"
            '    return "MISSING"\n'
            "  end tell\n"
            "end run"
        )
        ok, out = self._run_applescript(script, playlist_name, desc)
        return ok and out == "OK"

    def wait_for_playlist_sync(
        self,
        playlist_name: str,
        *,
        expected_min_tracks: int = 1,
        expected_first_title: str = "",
        max_wait_seconds: float = 10.0,
        schedule: Sequence[float] = SYNC_BACKOFF_SCHEDULE,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> bool:
        """Verify playlist sync in local Music.app using a tightened backoff capped at max_wait_seconds.

        Returns False if `expected_first_title` is set and never appears before timeout,
        preventing callers from accidentally playing a stale previous playlist.
        """
        deadline = clock_fn() + max(0.0, max_wait_seconds)
        step = 0
        nudged = False

        while True:
            exists, count, first_name = self.inspect_playlist(playlist_name)
            if exists and count >= expected_min_tracks:
                if not expected_first_title or _titles_match(first_name, expected_first_title):
                    return True

            # Nudge Music.app's local iCloud library once when playlist exists with stale content
            # to bypass Apple's ~25s APNs throttle on consecutive playlist updates.
            if exists and expected_first_title and not nudged:
                nudged = True
                self.nudge_icloud_sync(playlist_name)

            remaining = deadline - clock_fn()
            if remaining <= 0:
                logger.warning(
                    "iCloud sync check timed out after %.1fs (exists=%s, count=%d, first=%r, expected=%r)",
                    max_wait_seconds,
                    exists,
                    count,
                    first_name,
                    expected_first_title,
                )
                if expected_first_title:
                    return False
                return exists and count > 0

            delay = schedule[step] if step < len(schedule) else schedule[-1]
            sleep_fn(min(delay, remaining))
            step += 1

    def play_playlist_smart_seek(
        self,
        playlist_name: str,
        *,
        expected_first_title: str = "",
        seed_duration_ms: int = 0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> bool:
        """Play playlist and reliably preserve playback position across Lossless ALAC buffering."""
        prev_state, prev_name, saved_pos, prev_dur = self.get_playback_snapshot()
        t0 = clock_fn()

        ok = self.start_playlist_raw(playlist_name)
        if not ok:
            return False

        should_seek = (
            prev_state == "Playing"
            and saved_pos > 1.0
            and bool(expected_first_title)
            and _titles_match(prev_name, expected_first_title)
        )
        if not should_seek:
            return True

        # 1. Wait up to 2.5s at 150ms intervals for ALAC playback to actually enter Playing state.
        buf_deadline = clock_fn() + _SMART_SEEK_MAX_BUFFER_WAIT
        ready_dur = prev_dur
        while True:
            p_state, p_name, _p_pos, p_dur = self.get_playback_snapshot()
            if p_dur > 0:
                ready_dur = p_dur
            if p_state == "Playing" and _titles_match(p_name, expected_first_title):
                break
            remaining = buf_deadline - clock_fn()
            if remaining <= 0:
                break
            sleep_fn(min(_SMART_SEEK_POLL_INTERVAL, remaining))

        duration_sec = ready_dur if ready_dur > 0 else (seed_duration_ms / 1000.0)
        max_pos = max(0.0, duration_sec - 2.0) if duration_sec > 2.0 else None

        def _compute_target() -> float:
            raw_target = max(0.0, saved_pos + (clock_fn() - t0))
            return min(raw_target, max_pos) if max_pos is not None else raw_target

        # 2. Primary seek to elapsed-adjusted target position.
        target_pos = _compute_target()
        self.set_player_position(target_pos)

        # 3. Verify after 150ms; if Music.app ignored/drifted >1.5s during buffering, do one corrective seek.
        sleep_fn(_SMART_SEEK_VERIFY_DELAY)
        _, _, actual_pos, _ = self.get_playback_snapshot()
        if abs(actual_pos - target_pos) > _SMART_SEEK_DRIFT_TOLERANCE:
            logger.debug(
                "Smart Resume seek drift detected (actual=%.2fs vs target=%.2fs); retrying after 250ms",
                actual_pos,
                target_pos,
            )
            sleep_fn(_SMART_SEEK_RETRY_DELAY)
            refreshed_target = _compute_target()
            self.set_player_position(refreshed_target)

        return True

    def play_playlist(
        self,
        playlist_name: str,
        *,
        resume_mode: ResumeMode = ResumeMode.SMART_SEEK,
        expected_first_title: str = "",
        seed_duration_ms: int = 0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> bool:
        """Start native playback using the configured ResumeMode."""
        if resume_mode == ResumeMode.PAUSE_AND_START_FRESH:
            return self.start_playlist_raw(playlist_name)
        return self.play_playlist_smart_seek(
            playlist_name,
            expected_first_title=expected_first_title,
            seed_duration_ms=seed_duration_ms,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )

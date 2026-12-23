"""Tests for zero-polling Debouncer."""

import threading
import time

from apyt_music.debounce import Debouncer


def test_rapid_skipping_coalesces_to_final_track() -> None:
    debouncer = Debouncer(delay_seconds=0.12)
    received: list[str] = []
    done = threading.Event()

    def _cb(track_name: str) -> None:
        received.append(track_name)
        done.set()

    for name in ("Track 1", "Track 2", "Track 3", "Track 4", "Final Track"):
        debouncer.schedule(_cb, name)
        time.sleep(0.03)

    assert done.wait(timeout=1.0), "Debouncer callback did not fire"
    # Give extra margin to ensure no earlier timers leaked through
    time.sleep(0.15)
    assert received == ["Final Track"]


def test_cancel_prevents_execution() -> None:
    debouncer = Debouncer(delay_seconds=0.10)
    called = threading.Event()

    debouncer.schedule(called.set)
    assert debouncer.has_pending
    debouncer.cancel()
    assert not debouncer.has_pending

    assert not called.wait(timeout=0.20)

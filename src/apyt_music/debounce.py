"""Zero-polling debounce timer for rapid track-skip suppression."""

from __future__ import annotations

import threading
from typing import Any, Callable


class Debouncer:
    """Schedules a single trailing callback after delay_seconds with zero polling.

    Each call to `schedule` cancels any pending timer so rapid notifications
    coalesce into one invocation.
    """

    def __init__(self, delay_seconds: float = 2.0) -> None:
        self._delay = max(0.0, float(delay_seconds))
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._generation = 0

    @property
    def delay_seconds(self) -> float:
        return self._delay

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return self._timer is not None and self._timer.is_alive()

    def schedule(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """Cancel any pending execution and schedule `callback` after delay_seconds."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._generation += 1
            gen = self._generation

            def _run() -> None:
                with self._lock:
                    if gen != self._generation:
                        return
                    self._timer = None
                callback(*args, **kwargs)

            timer = threading.Timer(self._delay, _run)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def cancel(self) -> None:
        """Cancel any pending timer immediately."""
        with self._lock:
            self._generation += 1
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

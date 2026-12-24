from __future__ import annotations

from datetime import datetime, timedelta


class SandboxClock:
    """A virtual clock that only moves when told to. It never goes backwards."""

    def __init__(self, start: datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("the clock's start must carry a time zone")
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        if delta < timedelta(0):
            raise ValueError("the clock cannot go backwards")
        self._now += delta
        return self._now

    def set(self, moment: datetime) -> datetime:
        """Move to ``moment``. An earlier time is ignored, so events that
        arrive out of order cannot wind the clock back."""
        if moment.tzinfo is None:
            raise ValueError("a time must carry a time zone")
        if moment > self._now:
            self._now = moment
        return self._now

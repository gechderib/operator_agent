from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable


@runtime_checkable
class ClockPort(Protocol):
    """The only source of "now".

    A sales cycle of weeks runs in hours of virtual time, so nothing in the
    system may read the computer's clock to decide what is due.
    """

    def now(self) -> datetime:
        """The current virtual time, always with a time zone."""
        ...

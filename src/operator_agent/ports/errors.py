"""What can go wrong when calling an outside service."""

from __future__ import annotations


class PortError(Exception):
    """Base class for every failure of a port."""


class PortUnavailable(PortError):
    """The service did not answer, or answered that it is unavailable.

    The request **may still have been carried out**: a service can do the work
    and lose the answer. Never read this as "it did not happen". Try again with
    the same idempotency key, or read the state back.
    """


class PortRejected(PortError):
    """The service understood the request and refused it. Trying again will not help."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code

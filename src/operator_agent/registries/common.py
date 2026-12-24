"""Pieces shared by the three registry schemas."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# Ids are lower-case words joined by hyphens, so they are safe in keys, paths and logs.
EntryId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$", max_length=64)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6_000)]


class Entry(BaseModel):
    """Base of everything read from a registry file: unknown fields are an
    error, and a loaded entry cannot be changed."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Change(Entry):
    """One line of an entry's history: who changed it, when and why."""

    version: int = Field(ge=1)
    changed_on: date
    by: ShortText
    why: ShortText


class Versioned(Entry):
    id: EntryId
    version: int = Field(ge=1)
    lineage: tuple[Change, ...] = ()

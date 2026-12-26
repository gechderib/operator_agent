"""What the system does with its own record, with no model: score a forecast
that has come due, fold old notes about a team into one summary, and forget
what the owner asks to be forgotten.

All three run on the heartbeat or on an owner's event, are plain code, and are
safe to run again: a scored forecast is not scored twice, a folded note is not
folded twice, and a forgotten entry stays forgotten.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import (
    Forecast,
    InboundEvent,
    MemoryEntry,
    OutboxAction,
    Person,
    Prospect,
    WorkspaceFile,
)
from operator_agent.domain.enums import ActionType, MemoryScope, OutboxStatus

# --- forecasts ------------------------------------------------------------------------

# What a forecast may be about, and the action that counts towards it.
_COUNTED: dict[str, ActionType] = {
    "pilots_ordered": ActionType.SUBMIT_ORDER,
    "calls_booked": ActionType.BOOK_CALL,
    "messages_sent": ActionType.SEND_MAIL,
}
LESSON_BELOW = 0.5  # a forecast scored under this is worth a lesson of its own


async def _actual(db: AsyncSession, forecast: Forecast, name: str) -> int | None:
    start, end = forecast.made_at, forecast.due_at
    if name in _COUNTED:
        return int(
            await db.scalar(
                select(func.count())
                .select_from(OutboxAction)
                .where(
                    OutboxAction.owner_id == forecast.owner_id,
                    OutboxAction.action_type == _COUNTED[name],
                    OutboxAction.status == OutboxStatus.SENT,
                    OutboxAction.done_at >= start,
                    OutboxAction.done_at <= end,
                )
            )
            or 0
        )
    if name == "replies":
        return int(
            await db.scalar(
                select(func.count())
                .select_from(InboundEvent)
                .where(
                    InboundEvent.owner_id == forecast.owner_id,
                    InboundEvent.kind == "mail.received",
                    InboundEvent.virtual_at >= start,
                    InboundEvent.virtual_at <= end,
                )
            )
            or 0
        )
    return None  # not something this system can count: left out of the score


def closeness(expected: float, actual: float) -> float:
    """1.0 when the forecast was exact, 0.0 when it was off by the whole of
    the larger figure. The same rule whichever side was too high."""
    largest = max(abs(expected), abs(actual), 1.0)
    return round(max(0.0, 1.0 - abs(expected - actual) / largest), 3)


async def score_forecasts(db: AsyncSession, owner_id: str, now: datetime) -> int:
    """Each forecast whose time has come is set beside what happened. The
    result is kept on the forecast, which the planner is shown, and as a
    lesson in the system's memory."""
    due = list(
        await db.scalars(
            select(Forecast)
            .where(
                Forecast.owner_id == owner_id,
                Forecast.scored_at.is_(None),
                Forecast.due_at <= now,
            )
            .order_by(Forecast.due_at)
            .limit(20)
            .with_for_update(skip_locked=True)
        )
    )
    for forecast in due:
        actual: dict[str, Any] = {}
        scores: list[float] = []
        for name, expected in (forecast.expected or {}).items():
            if isinstance(expected, bool) or not isinstance(expected, int | float):
                continue
            counted = await _actual(db, forecast, name)
            if counted is None:
                continue
            actual[name] = counted
            scores.append(closeness(float(expected), float(counted)))
        forecast.actual = actual or {"note": "nothing in this forecast could be counted"}
        forecast.score = round(sum(scores) / len(scores), 3) if scores else None
        forecast.scored_at = now
        if forecast.score is None:
            continue
        wrong = forecast.score < LESSON_BELOW
        db.add(
            MemoryEntry(
                owner_id=owner_id,
                scope=MemoryScope.SYSTEM,
                subject_ref=owner_id,
                kind="lesson" if wrong else "forecast_result",
                content=(
                    f"Forecast '{forecast.subject}' expected {forecast.expected} and it turned "
                    f"out {actual} (score {forecast.score} of 1). "
                    + (
                        "It was far off: base the next forecast on what happened, not on the "
                        "target."
                        if wrong
                        else "It was close."
                    )
                )[:1000],
                source=f"forecast:{forecast.id}",
                importance=8 if wrong else 5,
                observed_at=now,
            )
        )
    return len(due)


# --- compaction -----------------------------------------------------------------------

COMPACT_ABOVE = 24  # live notes about one team before the oldest are folded
KEEP_WHOLE = 12  # the notes that stay as they are
PROTECTED_FROM = 8  # importance at or above this is never folded
_NEVER_FOLDED = frozenset({"summary", "owner_edit", "owner_change", "owner_page", "lesson"})


async def compact_memory(
    db: AsyncSession,
    owner_id: str,
    now: datetime,
    *,
    above: int = COMPACT_ABOVE,
    keep: int = KEEP_WHOLE,
) -> int:
    """When the notes about one team outgrow what an agent can be shown, the
    oldest ordinary ones are folded into one summary entry. Each folded note
    keeps its row and is marked as replaced by the summary.

    A promise is never touched by this: promises live in their own table and
    are shown whole. Neither is a note of high importance, the owner's own
    words, or an earlier summary."""
    crowded = (
        await db.execute(
            select(MemoryEntry.subject_ref)
            .where(
                MemoryEntry.owner_id == owner_id,
                MemoryEntry.scope == MemoryScope.PROSPECT,
                MemoryEntry.replaced_at.is_(None),
                MemoryEntry.forgotten_at.is_(None),
            )
            .group_by(MemoryEntry.subject_ref)
            .having(func.count() > above)
        )
    ).scalars()
    folded_in_all = 0
    for subject in list(crowded):
        live = list(
            await db.scalars(
                select(MemoryEntry)
                .where(
                    MemoryEntry.owner_id == owner_id,
                    MemoryEntry.scope == MemoryScope.PROSPECT,
                    MemoryEntry.subject_ref == subject,
                    MemoryEntry.replaced_at.is_(None),
                    MemoryEntry.forgotten_at.is_(None),
                )
                .order_by(MemoryEntry.observed_at.desc(), MemoryEntry.id)
            )
        )
        foldable = [
            entry
            for entry in live[keep:]
            if entry.importance < PROTECTED_FROM and entry.kind not in _NEVER_FOLDED
        ]
        if len(foldable) < 2:
            continue
        oldest_first = sorted(foldable, key=lambda entry: entry.observed_at)
        lines = [
            f"{entry.observed_at:%Y-%m-%d} ({entry.kind}) {entry.content[:160]}"
            for entry in oldest_first
        ]
        summary = MemoryEntry(
            owner_id=owner_id,
            scope=MemoryScope.PROSPECT,
            subject_ref=subject,
            kind="summary",
            content=(f"Summary of {len(foldable)} earlier notes. " + " | ".join(lines))[:3000],
            source=f"compaction:{subject}:{now.isoformat()}"[:200],
            importance=max(entry.importance for entry in foldable),
            observed_at=oldest_first[-1].observed_at,
            replaces_id=oldest_first[-1].id,
        )
        db.add(summary)
        for entry in foldable:
            entry.replaced_at = now
        folded_in_all += len(foldable)
    return folded_in_all


# --- forgetting -----------------------------------------------------------------------

FORGOTTEN = "[forgotten on request]"


async def forget(
    db: AsyncSession,
    owner_id: str,
    now: datetime,
    *,
    prospect_ref: str | None = None,
    person_ref: str | None = None,
) -> dict[str, int]:
    """Forget what is recorded about a team, or about one person in it. Each
    entry keeps its row, so the record shows that something was removed and
    when, and loses its content. The team's research file is deleted. What
    was sent, and the fact that someone asked to be left alone, are kept:
    those are the record the owner's rules rest on."""
    refs: set[str] = set()
    names: set[str] = set()
    if prospect_ref:
        refs.add(prospect_ref)
    if person_ref:
        person = await db.scalar(
            select(Person).where(Person.owner_id == owner_id, Person.external_ref == person_ref)
        )
        if person is not None:
            names.update(filter(None, (person.name, person.address, person.external_ref)))
            team = await db.get(Prospect, person.prospect_id)
            if team is not None and not prospect_ref:
                refs.add(team.external_ref)
    if not refs:
        return {"entries": 0, "files": 0}
    entries = list(
        await db.scalars(
            select(MemoryEntry).where(
                MemoryEntry.owner_id == owner_id,
                MemoryEntry.scope == MemoryScope.PROSPECT,
                MemoryEntry.subject_ref.in_(refs),
                MemoryEntry.forgotten_at.is_(None),
            )
        )
    )
    cleared = 0
    for entry in entries:
        # For one person: only the notes that name them. For a team: all of them.
        if names and not prospect_ref and not any(name in entry.content for name in names):
            continue
        entry.content = FORGOTTEN
        entry.forgotten_at = now
        cleared += 1
    files = 0
    if prospect_ref:
        removed = await db.execute(
            delete(WorkspaceFile).where(
                WorkspaceFile.owner_id == owner_id,
                WorkspaceFile.path.in_([f"research/{ref}.md" for ref in refs]),
            )
        )
        files = removed.rowcount or 0
    return {"entries": cleared, "files": files}

"""Small pieces the event handlers share."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import InboundEvent, MemoryEntry, Person, Task, TraceStep
from operator_agent.domain.enums import MemoryScope, Mode, TaskStatus
from operator_agent.registries import Registries


class TryLater(Exception):
    """The event cannot be handled yet (what it refers to is not recorded
    yet). It stays in the queue and is tried again."""


@dataclass(frozen=True)
class Ctx:
    registries: Registries
    mode: Mode


def later(a: datetime | None, b: datetime) -> datetime:
    return b if a is None or b > a else a


def agent_for(registries: Registries, trigger: str) -> str | None:
    """The agent whose registry entry lists this trigger."""
    for agent_id, agent in sorted(registries.agents.items()):
        if trigger in agent.triggers:
            return agent_id
    return None


async def queue_task(
    db: AsyncSession,
    event: InboundEvent,
    *,
    kind: str,
    agent: str,
    dedupe_key: str,
    payload: dict[str, Any],
    prospect_id: uuid.UUID | None = None,
    person_id: uuid.UUID | None = None,
    due_at: datetime | None = None,
) -> bool:
    """Queue one piece of work for an agent. False if it was queued before."""
    created = await db.scalar(
        insert(Task)
        .values(
            id=uuid.uuid4(),
            owner_id=event.owner_id,
            kind=kind,
            agent=agent,
            prospect_id=prospect_id,
            person_id=person_id,
            trigger=f"event:{event.kind}:{event.event_id}"[:200],
            dedupe_key=dedupe_key[:200],
            payload=payload,
            status=TaskStatus.QUEUED,
            due_at=due_at or event.virtual_at,
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[Task.owner_id, Task.dedupe_key])
        .returning(Task.id)
    )
    return created is not None


def remember(
    db: AsyncSession,
    event: InboundEvent,
    *,
    scope: MemoryScope,
    subject_ref: str,
    kind: str,
    content: str,
    importance: int,
) -> None:
    db.add(
        MemoryEntry(
            owner_id=event.owner_id,
            scope=scope,
            subject_ref=subject_ref[:200],
            kind=kind,
            content=content,
            source=f"event:{event.kind}:{event.event_id}"[:200],
            importance=importance,
            observed_at=event.virtual_at,
        )
    )


def trace(db: AsyncSession, event: InboundEvent, ctx: Ctx, result: dict[str, Any]) -> None:
    """One line in the record for what intake did with an event."""
    db.add(
        TraceStep(
            owner_id=event.owner_id,
            run_id=event.run_id,
            step="intake",
            trigger=f"event:{event.kind}:{event.event_id}"[:200],
            action=result,
            reason=str(result.get("outcome", "")),
            mode=ctx.mode,
            virtual_at=event.virtual_at,
        )
    )


async def ensure_person(
    db: AsyncSession,
    owner_id: str,
    prospect_id: Any,
    person_ref: str,
    *,
    name: str | None = None,
    role: str = "",
    address: str | None = None,
) -> Person:
    """The person with this market id, created if this is the first we hear of them."""
    person = await db.scalar(
        select(Person).where(Person.owner_id == owner_id, Person.external_ref == person_ref)
    )
    if person is None:
        person = Person(
            owner_id=owner_id,
            prospect_id=prospect_id,
            external_ref=person_ref,
            name=(name or person_ref)[:200],
            role=role,
            address=address or f"{person_ref}@market.invalid",
        )
        db.add(person)
        await db.flush()
    elif address and person.address.endswith("@market.invalid"):
        person.address = address
    return person

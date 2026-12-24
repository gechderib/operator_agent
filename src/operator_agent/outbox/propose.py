"""Putting a draft in the outbox. This is all an agent can do towards the world.

The row is written as ``proposed`` and nothing else happens here. Its key is
built from what the action means (who, what, which step), so proposing the
same thing twice gives back the first row instead of a second one.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import OutboxAction, Person, Prospect
from operator_agent.domain.enums import ActionSource, OutboxStatus
from operator_agent.domain.keys import meaning_key
from operator_agent.outbox.drafts import ACTION_FOR, CallDraft, Draft, MailDraft, OrderDraft


@dataclass(frozen=True)
class Proposed:
    action: OutboxAction
    created: bool  # False: this action was already in the outbox


async def _subject(
    db: AsyncSession, owner_id: str, draft: Draft
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The prospect and person a draft is about, found by the system and not
    taken from the agent's word."""
    if isinstance(draft, MailDraft):
        person = await db.scalar(
            select(Person).where(Person.owner_id == owner_id, Person.address == draft.mail.to)
        )
        return (person.prospect_id, person.id) if person else (None, None)

    prospect_ref = person_ref = None
    if isinstance(draft, CallDraft):
        prospect_ref, person_ref = draft.call.prospect_ref, draft.call.person_ref
    elif isinstance(draft, OrderDraft):
        prospect_ref = draft.order.prospect_ref
    if prospect_ref is None:
        return None, None

    prospect_id = await db.scalar(
        select(Prospect.id).where(
            Prospect.owner_id == owner_id, Prospect.external_ref == prospect_ref
        )
    )
    person_id = None
    if prospect_id is not None and person_ref is not None:
        person_id = await db.scalar(
            select(Person.id).where(
                Person.owner_id == owner_id,
                Person.prospect_id == prospect_id,
                Person.external_ref == person_ref,
            )
        )
    return prospect_id, person_id


async def propose(
    db: AsyncSession,
    *,
    owner_id: str,
    draft: Draft,
    key_parts: tuple[object, ...],
    created_by: str,
    now: datetime,
    product_id: str | None = None,
    source: ActionSource = ActionSource.AUTOMATED,
    task_id: uuid.UUID | None = None,
    registry_versions: dict[str, Any] | None = None,
) -> Proposed:
    """Write one draft to the outbox.

    ``key_parts`` name the subject and the step, for example
    ``(person_id, "followup", 2)``. The same parts always give the same key.
    """
    action_type = ACTION_FOR[type(draft)]
    key = meaning_key(action_type, *key_parts)
    prospect_id, person_id = await _subject(db, owner_id, draft)

    created = await db.scalar(
        insert(OutboxAction)
        .values(
            id=uuid.uuid4(),
            owner_id=owner_id,
            action_type=action_type,
            meaning_key=key,
            prospect_id=prospect_id,
            person_id=person_id,
            product_id=product_id,
            payload=draft.model_dump(mode="json"),
            source=source,
            created_by=created_by,
            task_id=task_id,
            registry_versions=registry_versions or {},
            status=OutboxStatus.PROPOSED,
            attempts=0,
            proposed_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxAction.owner_id, OutboxAction.meaning_key])
        .returning(OutboxAction.id)
    )
    action = await db.scalar(
        select(OutboxAction).where(
            OutboxAction.owner_id == owner_id, OutboxAction.meaning_key == key
        )
    )
    assert action is not None
    return Proposed(action=action, created=created is not None)

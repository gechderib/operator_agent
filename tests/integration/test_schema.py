"""The guarantees the database itself gives, whatever the code above it does."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from operator_agent.db import Base
from operator_agent.db.tables import (
    InboundEvent,
    MemoryEntry,
    OutboxAction,
    Person,
    Prospect,
    Task,
)
from operator_agent.domain.enums import (
    ActionType,
    ContactState,
    MemoryScope,
    OutboxStatus,
    TaskStatus,
)
from operator_agent.domain.keys import meaning_key

pytestmark = pytest.mark.integration

NOW = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)


def action(owner: str, key: str) -> OutboxAction:
    return OutboxAction(
        owner_id=owner,
        action_type=ActionType.SEND_MAIL,
        meaning_key=key,
        payload={"to": "a@b.example", "subject": "s", "body": "b"},
        created_by="outreach",
        proposed_at=NOW,
    )


async def test_the_database_matches_the_tables_in_code(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        in_database = set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))
    in_code = set(Base.metadata.tables)
    assert in_code <= in_database, f"run the migrations; missing: {in_code - in_database}"


async def test_every_table_carries_its_owner() -> None:
    for table in Base.metadata.tables.values():
        assert "owner_id" in table.columns, table.name


async def test_the_same_action_cannot_be_written_twice(session: AsyncSession) -> None:
    key = meaning_key(ActionType.SEND_MAIL, "person-1", "followup", 2)
    session.add(action("owner-a", key))
    await session.flush()

    session.add(action("owner-a", key))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_two_owners_may_use_the_same_key(session: AsyncSession) -> None:
    key = meaning_key(ActionType.SEND_MAIL, "person-1", "first")
    session.add_all([action("owner-a", key), action("owner-b", key)])
    await session.flush()

    rows = (
        await session.scalars(select(OutboxAction).where(OutboxAction.meaning_key == key))
    ).all()
    assert {row.owner_id for row in rows} == {"owner-a", "owner-b"}
    assert all(row.status is OutboxStatus.PROPOSED for row in rows)


async def test_an_event_is_saved_once_per_run(session: AsyncSession) -> None:
    def event() -> InboundEvent:
        return InboundEvent(
            owner_id="owner-a",
            run_id="run-1",
            event_id="evt-7",
            kind="mail.received",
            virtual_at=NOW,
            payload={},
        )

    session.add(event())
    await session.flush()
    session.add(event())
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_the_same_work_cannot_be_queued_twice(session: AsyncSession) -> None:
    def task() -> Task:
        return Task(
            owner_id="owner-a",
            kind="reply",
            agent="conversation",
            trigger="evt-7",
            dedupe_key="reply:evt-7",
            due_at=NOW,
        )

    first = task()
    session.add(first)
    await session.flush()
    assert first.status is TaskStatus.QUEUED

    session.add(task())
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_importance_must_be_between_one_and_ten(session: AsyncSession) -> None:
    session.add(
        MemoryEntry(
            owner_id="owner-a",
            scope=MemoryScope.PROSPECT,
            subject_ref="kestrel",
            kind="said",
            content="A similar tool once double-charged our customers.",
            source="evt-7",
            importance=11,
            observed_at=NOW,
        )
    )
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_a_value_outside_an_enum_is_refused_by_the_database(session: AsyncSession) -> None:
    prospect = Prospect(owner_id="owner-a", external_ref="kestrel", name="Kestrel Freight Tools")
    session.add(prospect)
    await session.flush()

    person = Person(
        owner_id="owner-a",
        prospect_id=prospect.id,
        name="Jonas Pike",
        address="jonas@kestrel.example",
    )
    session.add(person)
    await session.flush()
    assert person.contact_state is ContactState.OK

    with pytest.raises(IntegrityError):
        # Raw SQL on purpose: the check must hold even for code that bypasses the models.
        await session.execute(
            text("UPDATE people SET contact_state = 'maybe' WHERE id = :id"), {"id": person.id}
        )


async def test_one_address_is_one_person_per_owner(session: AsyncSession) -> None:
    prospect = Prospect(owner_id="owner-a", external_ref="kestrel", name="Kestrel")
    session.add(prospect)
    await session.flush()

    def person() -> Person:
        return Person(
            owner_id="owner-a",
            prospect_id=prospect.id,
            name="Jonas",
            address="jonas@kestrel.example",
        )

    session.add(person())
    await session.flush()
    session.add(person())
    with pytest.raises(IntegrityError):
        await session.flush()

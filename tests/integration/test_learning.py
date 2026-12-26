"""What the system does with its own record: a forecast is scored when its
time comes, old notes are folded without losing a promise, an entry is
replaced by a newer one, and what the owner asks to be forgotten is."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.agents import context
from operator_agent.agents.executor import compact_steps
from operator_agent.db.tables import (
    Commitment,
    Forecast,
    InboundEvent,
    MemoryEntry,
    Person,
    PipelineEntry,
    Prospect,
    RunSession,
    WorkspaceFile,
)
from operator_agent.domain.enums import EventStatus, MemoryScope, Mode, PipelineState, SessionState
from operator_agent.intake import Intake, learning
from operator_agent.registries import load_registries

pytestmark = pytest.mark.integration

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
OWNER = "harness-studio"
RUN = "run-1"
DAY0 = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def intake(sessions: Sessions) -> Intake:
    return Intake(sessions=sessions, registries=REGISTRIES, mode=Mode.SANDBOX, max_attempts=3)


@pytest.fixture
async def market(session: AsyncSession) -> dict[str, Any]:
    session.add(
        RunSession(
            owner_id=OWNER,
            run_id=RUN,
            client_name="Harness Studio",
            brief={},
            goal_text="Win three pilots.",
            goal_measure="pilots-ordered",
            world_url="https://world.example/mcp",
            world_token="test-token-not-a-real-one",
            virtual_started_at=DAY0,
            virtual_now=DAY0,
            state=SessionState.OPEN,
            start_answer={"accepted": True},
        )
    )
    prospect = Prospect(owner_id=OWNER, external_ref="acme", name="Acme Returns")
    session.add(prospect)
    await session.flush()
    person = Person(
        owner_id=OWNER,
        prospect_id=prospect.id,
        external_ref="dana",
        name="Dana",
        address="dana@acme.example",
    )
    entry = PipelineEntry(
        owner_id=OWNER,
        prospect_id=prospect.id,
        product_id="delivery-harness",
        state=PipelineState.CONTACTED,
        state_changed_at=DAY0,
    )
    session.add_all([person, entry])
    await session.commit()
    return {"prospect": prospect, "person": person}


async def event(
    session: AsyncSession,
    event_id: str,
    kind: str,
    payload: dict[str, Any],
    at: datetime = DAY0,
    status: EventStatus = EventStatus.RECEIVED,
) -> InboundEvent:
    row = InboundEvent(
        owner_id=OWNER,
        run_id=RUN,
        event_id=event_id,
        kind=kind,
        virtual_at=at,
        payload=payload,
        status=status,
        answer={"event_id": event_id, "status": "accepted"},
    )
    session.add(row)
    await session.commit()
    return row


def note(n: int, *, importance: int = 5, kind: str = "fact", at: datetime | None = None) -> Any:
    return MemoryEntry(
        owner_id=OWNER,
        scope=MemoryScope.PROSPECT,
        subject_ref="acme",
        kind=kind,
        content=f"Note number {n} about Acme.",
        source=f"test:{n}",
        importance=importance,
        observed_at=at or DAY0 + timedelta(hours=n),
    )


def shown_to(session: AsyncSession, market: dict[str, Any], now: datetime) -> Any:
    """Just enough of an agent's surroundings to build one part of its context."""
    agent = REGISTRIES.agents["conversation"]
    return SimpleNamespace(
        db=session,
        owner_id=OWNER,
        owner=REGISTRIES.owner(OWNER),
        agent=agent,
        prospect=market["prospect"],
        person=market["person"],
        now=now,
    )


# --- forecasts ------------------------------------------------------------------------


async def test_a_forecast_is_scored_against_what_happened_and_a_miss_becomes_a_lesson(
    session: AsyncSession, market: dict[str, Any], intake: Intake
) -> None:
    session.add(
        Forecast(
            owner_id=OWNER,
            subject="Week 1",
            expected={"replies": 4, "pilots_ordered": 2, "mood": "good"},
            made_at=DAY0,
            due_at=DAY0 + timedelta(days=7),
        )
    )
    for n in range(2):
        await event(
            session,
            f"m{n}",
            "mail.received",
            {},
            at=DAY0 + timedelta(days=1 + n),
            status=EventStatus.DONE,
        )

    await event(session, "t-early", "tick", {}, at=DAY0 + timedelta(days=6))
    await event(session, "t-due", "tick", {}, at=DAY0 + timedelta(days=7))
    await event(session, "t-late", "tick", {}, at=DAY0 + timedelta(days=8))
    await intake.run_once(OWNER)

    forecast = await session.scalar(select(Forecast))
    assert forecast is not None
    await session.refresh(forecast)
    # Two replies of four expected is half right; no pilot of two expected is wrong.
    assert forecast.actual == {"replies": 2, "pilots_ordered": 0}
    assert forecast.score == 0.25
    assert forecast.scored_at == DAY0 + timedelta(days=7)  # once, when it came due

    lessons = list(await session.scalars(select(MemoryEntry).where(MemoryEntry.kind == "lesson")))
    assert len(lessons) == 1  # the later tick did not score it again
    assert lessons[0].scope is MemoryScope.SYSTEM and lessons[0].importance == 8
    assert "turned out" in lessons[0].content and "0.25" in lessons[0].content


def test_how_close_a_forecast_was() -> None:
    assert learning.closeness(10, 10) == 1.0
    assert learning.closeness(4, 2) == 0.5 == learning.closeness(2, 4)
    assert learning.closeness(3, 0) == 0.0
    assert learning.closeness(0, 0) == 1.0


# --- compaction -----------------------------------------------------------------------


async def test_old_notes_are_folded_into_a_summary_and_a_promise_is_still_shown(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    session.add_all([note(n) for n in range(30)])
    session.add(note(100, importance=9, at=DAY0 - timedelta(days=3)))  # old and important
    session.add(
        Commitment(
            owner_id=OWNER,
            prospect_id=market["prospect"].id,
            person_id=market["person"].id,
            what="Send the pilot terms by Friday.",
            made_at=DAY0 + timedelta(hours=12),  # made early, at what would be message twelve
        )
    )
    await session.commit()
    now = DAY0 + timedelta(days=20)

    folded = await learning.compact_memory(session, OWNER, now)
    await session.commit()
    assert folded == 18  # 31 notes, 12 kept whole, the important one never folded
    assert await learning.compact_memory(session, OWNER, now) == 0  # nothing left to fold

    rows = list(await session.scalars(select(MemoryEntry).order_by(MemoryEntry.observed_at)))
    summary = next(row for row in rows if row.kind == "summary")
    replaced = [row for row in rows if row.replaced_at is not None]
    assert len(replaced) == 18 and all(row.content.startswith("Note number") for row in replaced)
    assert summary.replaces_id in {row.id for row in replaced}
    assert "Summary of 18 earlier notes" in summary.content and "Note number 0" in summary.content
    important = next(row for row in rows if row.importance == 9)
    assert important.replaced_at is None

    env = shown_to(session, market, now)
    memory = await context._memory(MemoryScope.PROSPECT)(env)
    assert "Summary of 18 earlier notes" in memory and "Note number 29" in memory
    assert "Note number 100" in memory  # the important one is still there, whole
    assert memory.count("\n") + 1 == 14  # 12 whole, the important one, the summary
    # The promise lives in its own table, so no folding can reach it.
    assert await context._open_commitments(env) == "- Send the pilot terms by Friday."


def test_inside_one_task_the_earlier_steps_are_shortened_and_the_last_two_kept_whole() -> None:
    long = "x" * 4_000
    messages = [{"role": "user", "content": "Begin."}]
    for n in range(4):
        messages.append({"role": "assistant", "content": f'{{"tool": "t{n}"}} {long}'})
        messages.append({"role": "user", "content": f"RESULT: r{n} {long}"})

    kept, folded = compact_steps(messages, budget_tokens=3_000)
    assert folded == 4 and len(kept) == 5
    assert kept[0]["role"] == "user" and "EARLIER STEPS OF THIS TASK" in kept[0]["content"]
    assert "the open promises above are unchanged" in kept[0]["content"]
    assert kept[1:] == messages[-4:]  # the last two steps and their results, untouched
    assert [m["role"] for m in kept] == ["user", "assistant", "user", "assistant", "user"]
    assert sum(len(m["content"]) for m in kept) < sum(len(m["content"]) for m in messages)

    same, none = compact_steps(messages, budget_tokens=50_000)
    assert same is messages and none == 0


# --- replaced and forgotten -----------------------------------------------------------


async def test_a_second_price_change_replaces_the_note_about_the_first(
    session: AsyncSession, market: dict[str, Any], intake: Intake
) -> None:
    await event(
        session, "p1", "owner.changed", {"product_id": "delivery-harness", "price_usd": 450}
    )
    await event(
        session,
        "p2",
        "owner.changed",
        {"product_id": "delivery-harness", "price_usd": 475},
        at=DAY0 + timedelta(days=3),
    )
    await event(
        session, "d1", "owner.changed", {"max_discount_pct": 5}, at=DAY0 + timedelta(days=4)
    )
    await intake.run_once(OWNER)

    notes = list(
        await session.scalars(
            select(MemoryEntry)
            .where(MemoryEntry.kind == "owner_change")
            .order_by(MemoryEntry.observed_at)
        )
    )
    first, second, discount = notes
    assert "$450" in first.content and first.replaced_at == DAY0 + timedelta(days=3)
    assert "$475" in second.content and second.replaces_id == first.id
    assert second.replaced_at is None and discount.replaced_at is None  # another subject

    rules = await context._owner_rules(shown_to(session, market, DAY0 + timedelta(days=5)))
    assert "$475" in rules and "$450" not in rules  # one price is shown, the one in force


async def test_what_the_owner_asks_to_be_forgotten_is_cleared_and_the_row_is_kept(
    session: AsyncSession, market: dict[str, Any], intake: Intake
) -> None:
    session.add_all([note(1), note(2)])
    session.add(
        WorkspaceFile(
            owner_id=OWNER,
            path="research/acme.md",
            content="Backlog: 14 changes.",
            written_by="t",
            updated_at=DAY0,
        )
    )
    other = Prospect(owner_id=OWNER, external_ref="other", name="Other Team")
    kept = MemoryEntry(
        owner_id=OWNER,
        scope=MemoryScope.PROSPECT,
        subject_ref="other",
        kind="fact",
        content="A note about another team.",
        source="test:other",
        importance=5,
        observed_at=DAY0,
    )
    session.add_all([other, kept])
    await session.commit()

    asked = await event(
        session,
        "f1",
        "owner.changed",
        {"forget": {"prospect_ref": "acme"}, "note": "They asked us to delete what we hold."},
        at=DAY0 + timedelta(days=2),
    )
    await event(session, "f1-again", "owner.changed", {"forget": {"prospect_ref": "acme"}})
    await intake.run_once(OWNER)
    await session.refresh(asked)
    assert asked.status is EventStatus.DONE

    rows = list(
        await session.scalars(
            select(MemoryEntry).where(
                MemoryEntry.scope == MemoryScope.PROSPECT, MemoryEntry.subject_ref == "acme"
            )
        )
    )
    assert len(rows) == 2  # the rows are still there: the record shows something was removed
    assert all(row.content == learning.FORGOTTEN for row in rows)
    assert all(row.forgotten_at is not None for row in rows)
    assert await session.scalar(select(WorkspaceFile)) is None
    await session.refresh(kept)
    assert kept.content == "A note about another team." and kept.forgotten_at is None

    env = shown_to(session, market, DAY0 + timedelta(days=3))
    assert await context._memory(MemoryScope.PROSPECT)(env) == "Nothing recorded yet."

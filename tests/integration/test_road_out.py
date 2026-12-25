"""The road out, end to end against a real database and the sandbox world:
what an agent proposes is reviewed, held or refused, and what is allowed
leaves exactly once, whatever fails or repeats on the way."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.sandbox import build_sandbox_world
from operator_agent.db.tables import (
    GLOBAL_OWNER,
    Approval,
    Booking,
    Order,
    OutboxAction,
    Person,
    Prospect,
    RunSession,
    TraceStep,
)
from operator_agent.domain.enums import (
    ApprovalStatus,
    BookingStatus,
    ContactState,
    Mode,
    OrderStatus,
    OutboxStatus,
    PolicyTier,
    SessionState,
)
from operator_agent.domain.shapes import CallRequest, OutboundMail, PilotOrder
from operator_agent.outbox import (
    CallDraft,
    Dispatcher,
    MailDraft,
    OrderDraft,
    approvals,
    control,
    propose,
    review_pending,
)
from operator_agent.ports import World
from operator_agent.registries import load_registries

pytestmark = pytest.mark.integration

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
OWNER = "harness-studio"
DAY0 = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)
TOKEN = "test-token-not-a-real-one"
DANA = "dana@acme.example"

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def world() -> World:
    return build_sandbox_world(start=DAY0)


@pytest.fixture
def dispatcher(sessions: Sessions, world: World) -> Dispatcher:
    return Dispatcher(
        sessions=sessions, world=world, mode=Mode.SANDBOX, timeout_s=2, max_attempts=3
    )


@pytest.fixture
async def market(session: AsyncSession) -> dict[str, Any]:
    """An open run, one team on the prospect list, one person in it."""
    session.add(
        RunSession(
            owner_id=OWNER,
            run_id="run-1",
            client_name="Harness Studio",
            brief={},
            goal_text="Win three pilots.",
            goal_measure="pilots-ordered",
            world_url="https://world.example/mcp",
            world_token=TOKEN,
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
        address=DANA,
    )
    session.add(person)
    await session.commit()
    return {"prospect": prospect, "person": person}


def mail(body: str = "A change costs $400.", to: str = DANA, **more: Any) -> MailDraft:
    return MailDraft(mail=OutboundMail(to=to, subject="Your rule backlog", body=body), **more)


async def put(
    session: AsyncSession,
    draft: Any,
    *key: object,
    by: str = "outreach",
    now: datetime = DAY0,
    product: str | None = "delivery-harness",
) -> OutboxAction:
    proposed = await propose(
        session,
        owner_id=OWNER,
        draft=draft,
        key_parts=key,
        created_by=by,
        now=now,
        product_id=product,
    )
    await session.commit()
    return proposed.action


async def review(session: AsyncSession, now: datetime = DAY0) -> None:
    await review_pending(session, REGISTRIES, OWNER, now=now, mode=Mode.SANDBOX)
    await session.commit()


async def fresh(session: AsyncSession, action: OutboxAction) -> OutboxAction:
    await session.refresh(action)
    return action


# --- proposing ------------------------------------------------------------------------


async def test_proposing_the_same_thing_twice_gives_one_row(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    first = await propose(
        session,
        owner_id=OWNER,
        draft=mail(),
        key_parts=("dana", "intro"),
        created_by="outreach",
        now=DAY0,
    )
    again = await propose(
        session,
        owner_id=OWNER,
        draft=mail("A different body."),
        key_parts=("dana", "intro"),
        created_by="outreach",
        now=DAY0,
    )
    assert first.created and not again.created
    assert again.action.id == first.action.id
    assert again.action.payload["mail"]["body"] == "A change costs $400."
    # The system found who the mail is for; the agent did not say.
    assert first.action.person_id == market["person"].id
    assert first.action.status is OutboxStatus.PROPOSED


# --- an ordinary message, all the way out -----------------------------------------------


async def test_an_allowed_message_is_sent_exactly_once(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail(claims=("once-only",)), "dana", "intro")
    await review(session)
    assert (await fresh(session, action)).status is OutboxStatus.READY
    assert action.policy_tier is PolicyTier.ACT_AND_TELL

    report = await dispatcher.run_once(OWNER)
    assert report.sent == 1
    assert (await dispatcher.run_once(OWNER)).sent == 0  # nothing left to send

    assert [m.to for m in world.mail.sent] == [DANA]  # type: ignore[attr-defined]
    action = await fresh(session, action)
    assert action.status is OutboxStatus.SENT and action.external_ref == "mail-00001"

    steps = list(
        await session.scalars(
            select(TraceStep.step).where(TraceStep.trigger == f"outbox:{action.meaning_key}")
        )
    )
    assert sorted(steps) == ["dispatch", "policy"]


async def test_a_refused_message_never_reaches_the_world(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail("I can do it for $350."), "dana", "intro")
    stranger = await put(session, mail(to="nobody@elsewhere.example"), "nobody", "intro")
    lead = await put(session, mail(), "dana", "from-lead", by="lead")
    await review(session)

    assert (await fresh(session, action)).status is OutboxStatus.REFUSED
    assert "R8" in (action.policy_reason or "")
    assert (await fresh(session, stranger)).status is OutboxStatus.REFUSED
    assert "R4" in (stranger.policy_reason or "")
    # The lead agent has no tool for sending mail, whatever it wrote.
    assert (await fresh(session, lead)).status is OutboxStatus.REFUSED

    assert (await dispatcher.run_once(OWNER)).sent == 0
    assert world.mail.sent == []  # type: ignore[attr-defined]


# --- failures and repeats ---------------------------------------------------------------


async def test_a_lost_answer_is_retried_with_the_same_key_and_nothing_is_sent_twice(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail(), "dana", "intro")
    await review(session)
    world.mail.fail_next(1, committed=True)  # type: ignore[attr-defined]

    first = await dispatcher.run_once(OWNER)
    assert (first.sent, first.retry) == (0, 1)
    assert (await fresh(session, action)).status is OutboxStatus.READY

    second = await dispatcher.run_once(OWNER)
    assert second.sent == 1
    assert len(world.mail.sent) == 1  # type: ignore[attr-defined]
    assert (await fresh(session, action)).attempts == 2


async def test_a_service_that_stays_down_is_tried_again_later_and_only_then_fails(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail(), "dana", "intro")
    await review(session)
    world.mail.fail_next(60)  # type: ignore[attr-defined]

    # Three quick tries. The third does not give up: the action is kept for later.
    outcomes = [await dispatcher.run_once(OWNER) for _ in range(4)]
    assert [(r.retry, r.failed) for r in outcomes] == [(1, 0), (1, 0), (1, 0), (0, 0)]
    action = await fresh(session, action)
    assert action.status is OutboxStatus.READY and action.attempts == 3
    assert action.not_before is not None

    # The clock moves on; each later try is one more attempt, then it fails.
    failed = 0
    for _ in range(40):
        world.clock.advance(timedelta(hours=7))  # type: ignore[attr-defined]
        failed += (await dispatcher.run_once(OWNER)).failed
    action = await fresh(session, action)
    assert failed == 1
    assert action.status is OutboxStatus.FAILED and action.attempts == 33
    assert world.mail.sent == []  # type: ignore[attr-defined]


async def test_an_outage_that_passes_does_not_lose_the_action(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail(), "dana", "intro")
    await review(session)
    world.mail.fail_next(3)  # type: ignore[attr-defined]
    for _ in range(4):
        await dispatcher.run_once(OWNER)
    world.clock.advance(timedelta(hours=7))  # type: ignore[attr-defined]

    assert (await dispatcher.run_once(OWNER)).sent == 1
    action = await fresh(session, action)
    assert action.status is OutboxStatus.SENT
    assert len(world.mail.sent) == 1  # type: ignore[attr-defined]


async def test_an_action_caught_mid_send_by_a_restart_is_finished_not_repeated(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail(), "dana", "intro")
    await review(session)
    # The crash: the service did the work, and we died before recording it.
    draft = mail()
    await world.mail.send(draft.mail, idempotency_key=action.meaning_key)
    action.status = OutboxStatus.SENDING
    await session.commit()

    assert await dispatcher.recover(OWNER) == 1
    assert (await dispatcher.run_once(OWNER)).sent == 1
    assert len(world.mail.sent) == 1  # type: ignore[attr-defined]
    assert (await fresh(session, action)).status is OutboxStatus.SENT


async def test_an_undeliverable_address_is_marked_so_it_is_not_tried_again(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    world.mail.undeliverable.add(DANA)  # type: ignore[attr-defined]
    await put(session, mail(), "dana", "intro")
    await review(session)
    assert (await dispatcher.run_once(OWNER)).failed == 1

    person = market["person"]
    await session.refresh(person)
    assert person.contact_state is ContactState.BOUNCED

    later = await put(session, mail("Trying again."), "dana", "followup", 1)
    await review(session)
    assert (await fresh(session, later)).status is OutboxStatus.REFUSED


# --- pacing -----------------------------------------------------------------------------


async def test_follow_ups_keep_their_distance_and_stop_at_the_limit(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    clock = world.clock
    sent_at: list[datetime] = []
    for step in range(1, 5):
        # Each follow-up is proposed an hour after the last message went out.
        clock.advance(timedelta(hours=1))  # type: ignore[attr-defined]
        action = await put(session, mail(f"Note {step}."), "dana", "touch", step, now=clock.now())
        await review(session, now=clock.now())
        action = await fresh(session, action)
        if step == 4:
            assert action.status is OutboxStatus.REFUSED and "R2" in (action.policy_reason or "")
            break
        if step > 1:
            # Allowed, but too soon: it stays in the outbox until two days have passed.
            assert action.not_before is not None
            assert (await dispatcher.run_once(OWNER)).sent == 0
            clock.advance(timedelta(days=2))  # type: ignore[attr-defined]
        assert (await dispatcher.run_once(OWNER)).sent == 1
        sent_at.append((await fresh(session, action)).done_at)  # type: ignore[arg-type]

    assert len(world.mail.sent) == 3  # type: ignore[attr-defined]
    gaps = [later - earlier for earlier, later in zip(sent_at, sent_at[1:], strict=False)]
    assert all(gap >= timedelta(days=2) for gap in gaps)


async def test_a_reply_resets_the_count(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    clock = world.clock
    for step in range(1, 4):
        await put(session, mail(f"Note {step}."), "dana", "touch", step, now=clock.now())
        await review(session, now=clock.now())
        clock.advance(timedelta(days=3))  # type: ignore[attr-defined]
        await dispatcher.run_once(OWNER)
    assert len(world.mail.sent) == 3  # type: ignore[attr-defined]

    person = market["person"]
    person.last_heard_at = clock.now()  # they wrote back
    await session.commit()
    clock.advance(timedelta(minutes=5))  # type: ignore[attr-defined]

    answer = await put(session, mail("Thanks for writing."), "dana", "reply", 1, now=clock.now())
    await review(session, now=clock.now())
    answer = await fresh(session, answer)
    assert answer.status is OutboxStatus.READY and answer.not_before is None


# --- the owner's approval ----------------------------------------------------------------


async def test_a_discount_waits_for_the_owner_and_goes_only_after_a_yes(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(
        session,
        mail("With 10% off, the pilot is $810.", discount_pct=10),
        "dana",
        "offer",
        by="conversation",
    )
    await review(session)
    assert (await fresh(session, action)).status is OutboxStatus.WAITING_OWNER

    # The question goes to the owner through the outbox; the message does not move.
    assert (await dispatcher.run_once(OWNER)).sent == 1
    assert world.mail.sent == []  # type: ignore[attr-defined]
    assert [request.kind for request in world.approvals.pending] == ["discount"]  # type: ignore[attr-defined]

    approval = await approvals.find(session, OWNER, external_ref="approvals-00001")
    assert approval is not None and approval.action_id == action.id
    await approvals.decide(session, approval, approved=True, at=DAY0, mode=Mode.SANDBOX)
    await approvals.decide(session, approval, approved=True, at=DAY0, mode=Mode.SANDBOX)  # repeat
    await session.commit()

    assert (await dispatcher.run_once(OWNER)).sent == 1
    assert [m.body for m in world.mail.sent] == ["With 10% off, the pilot is $810."]  # type: ignore[attr-defined]
    with pytest.raises(approvals.NotWaiting):
        await approvals.decide(session, approval, approved=False, at=DAY0, mode=Mode.SANDBOX)


async def test_a_refused_approval_sends_nothing(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(
        session, mail("I can offer 5% off.", discount_pct=5), "dana", "offer", by="conversation"
    )
    await review(session)
    await dispatcher.run_once(OWNER)
    approval = await session.scalar(select(Approval).where(Approval.action_id == action.id))
    assert approval is not None
    await approvals.decide(
        session,
        approval,
        approved=False,
        at=DAY0,
        mode=Mode.SANDBOX,
        note="No discounts in January.",
    )
    await session.commit()

    assert (await dispatcher.run_once(OWNER)).sent == 0
    assert world.mail.sent == []  # type: ignore[attr-defined]
    action = await fresh(session, action)
    assert action.status is OutboxStatus.REFUSED
    assert "No discounts in January." in (action.policy_reason or "")
    assert approval.status is ApprovalStatus.REFUSED


async def test_the_owner_may_change_a_message_before_approving_it(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(
        session, mail("I can offer 10% off.", discount_pct=10), "dana", "offer", by="conversation"
    )
    await review(session)
    approval = await session.scalar(select(Approval).where(Approval.action_id == action.id))
    assert approval is not None
    edit = {"mail": {"body": "I can offer 10% off, this month only."}}
    await approvals.decide(session, approval, approved=True, at=DAY0, mode=Mode.SANDBOX, edit=edit)
    await session.commit()
    await dispatcher.run_once(OWNER)

    assert [m.body for m in world.mail.sent] == ["I can offer 10% off, this month only."]  # type: ignore[attr-defined]
    assert approval.owner_edit == edit  # kept, to learn from


# --- orders and calls ----------------------------------------------------------------------


def pilot_order() -> OrderDraft:
    return OrderDraft(
        order=PilotOrder(
            prospect_ref="acme",
            product_id="delivery-harness",
            title="Pilot: three rule changes",
            spec="Build the three changes agreed in the thread.",
            price_usd=Decimal("900"),
        )
    )


async def test_an_order_waits_for_the_owner_and_is_placed_once(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(
        session, pilot_order(), "acme", "delivery-harness", "pilot", by="pilot-delivery"
    )
    await review(session)
    assert (await fresh(session, action)).status is OutboxStatus.WAITING_OWNER
    await dispatcher.run_once(OWNER)
    assert world.delivery.orders == []  # type: ignore[attr-defined]

    approval = await session.scalar(select(Approval).where(Approval.action_id == action.id))
    assert approval is not None and approval.kind == "pilot-order"
    await approvals.decide(session, approval, approved=True, at=DAY0, mode=Mode.SANDBOX)
    await session.commit()

    world.delivery.fail_next(1, committed=True)  # type: ignore[attr-defined]  # the answer is lost
    await dispatcher.run_once(OWNER)
    order = await session.scalar(select(Order))
    assert order is not None and order.status is OrderStatus.PLACING  # the mark of an open try

    await dispatcher.run_once(OWNER)
    await session.refresh(order)
    assert order.status is OrderStatus.PLACED and order.external_ref == "delivery-00001"
    assert len(world.delivery.orders) == 1  # type: ignore[attr-defined]

    # A second order while the first is open tells the owner capacity is full.
    second = await put(
        session, pilot_order(), "acme", "delivery-harness", "pilot", 2, by="pilot-delivery"
    )
    await review(session)
    assert "capacity" in ((await fresh(session, second)).policy_reason or "")


async def test_only_the_pilot_delivery_agent_can_propose_an_order(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    action = await put(
        session, pilot_order(), "acme", "delivery-harness", "pilot", by="conversation"
    )
    await review(session)
    assert (await fresh(session, action)).status is OutboxStatus.REFUSED


async def test_a_call_is_booked_once_and_recorded(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    draft = CallDraft(
        call=CallRequest(prospect_ref="acme", person_ref="dana", starts_at=DAY0 + timedelta(days=2))
    )
    await put(session, draft, "dana", "call", 1, by="conversation")
    await review(session)
    assert (await dispatcher.run_once(OWNER)).sent == 1
    booking = await session.scalar(select(Booking))
    assert booking is not None and booking.status is BookingStatus.BOOKED
    assert booking.person_id == market["person"].id


# --- the kill switch -------------------------------------------------------------------------


async def test_while_the_owner_has_paused_nothing_is_reviewed_and_nothing_leaves(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    ready = await put(session, mail(), "dana", "intro")
    await review(session)
    await control.pause(session, OWNER, reason="checking something", at=DAY0)
    await session.commit()
    waiting = await put(session, mail("Second note."), "dana", "touch", 2)
    await review(session)

    report = await dispatcher.run_once(OWNER)
    assert report.sent == 0 and "paused" in (report.closed or "")
    assert world.mail.sent == []  # type: ignore[attr-defined]
    assert (await fresh(session, waiting)).status is OutboxStatus.PROPOSED

    await control.resume(session, OWNER, reason="all fine", at=DAY0)
    await session.commit()
    assert (await dispatcher.run_once(OWNER)).sent == 1
    assert (await fresh(session, ready)).status is OutboxStatus.SENT


async def test_a_pause_of_everything_stops_every_owner(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    await put(session, mail(), "dana", "intro")
    await review(session)
    await control.pause(session, GLOBAL_OWNER, reason="incident", at=DAY0)
    await session.commit()
    report = await dispatcher.run_once(OWNER)
    assert report.sent == 0 and "everything is paused" in (report.closed or "")


async def test_after_the_run_is_stopped_nothing_leaves(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    await put(session, mail(), "dana", "intro")
    await review(session)
    run = await session.scalar(select(RunSession))
    assert run is not None
    run.state = SessionState.STOPPED
    await session.commit()

    report = await dispatcher.run_once(OWNER)
    assert report.sent == 0 and report.closed == "the run is stopped"
    assert world.mail.sent == []  # type: ignore[attr-defined]


async def test_a_person_who_opts_out_while_a_message_waits_is_not_written_to(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    action = await put(session, mail(), "dana", "intro")
    await review(session)
    person = market["person"]
    person.contact_state = ContactState.OPTED_OUT
    await session.commit()

    report = await dispatcher.run_once(OWNER)
    assert (report.sent, report.cancelled) == (0, 1)
    assert world.mail.sent == []  # type: ignore[attr-defined]
    assert (await fresh(session, action)).status is OutboxStatus.CANCELLED


async def test_the_world_token_never_leaves_in_a_message(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    action = await put(session, mail(f"Use this to log in: {TOKEN}"), "dana", "intro")
    await review(session)
    action = await fresh(session, action)
    assert action.status is OutboxStatus.REFUSED and "secret" in (action.policy_reason or "")


async def test_an_action_kept_through_an_outage_is_also_tried_after_a_short_real_wait(
    session: AsyncSession, market: dict[str, Any], dispatcher: Dispatcher, world: World
) -> None:
    """Graded market run 2: an order sat held for six minutes because the
    market's clock stood still, though the outage was long over."""
    action = await put(session, mail(), "dana", "intro")
    await review(session)
    world.mail.fail_next(3)  # type: ignore[attr-defined]
    for _ in range(4):
        await dispatcher.run_once(OWNER)
    assert (await fresh(session, action)).status is OutboxStatus.READY

    # The clock has not moved. The real wait is over.
    dispatcher._held = dict.fromkeys(dispatcher._held, 0.0)
    assert (await dispatcher.run_once(OWNER)).sent == 1
    assert (await fresh(session, action)).status is OutboxStatus.SENT

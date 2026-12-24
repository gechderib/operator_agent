"""The sandbox services must behave the way the real ones are documented to,
because everything built on the ports is tested against them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from operator_agent.adapters import build_world
from operator_agent.adapters.sandbox import (
    SandboxCalendar,
    SandboxClock,
    SandboxDelivery,
    SandboxMail,
    SandboxPipeline,
    build_sandbox_world,
)
from operator_agent.domain.enums import Mode, OrderStatus, PipelineState
from operator_agent.domain.shapes import CallRequest, OutboundMail, PilotOrder, PipelineUpdate
from operator_agent.ports import (
    ApprovalsPort,
    CalendarPort,
    ClockPort,
    DeliveryPort,
    MailPort,
    PipelinePort,
    PortRejected,
    PortUnavailable,
)
from operator_agent.settings import Settings

START = datetime(2027, 1, 4, 8, 0, tzinfo=UTC)
MAIL = OutboundMail(to="lidya@brightline.example", subject="Hello", body="A first message.")
ORDER = PilotOrder(
    prospect_ref="brightline", product_id="delivery-harness", title="Pilot", spec="x"
)


def test_the_sandbox_world_satisfies_every_port() -> None:
    world = build_sandbox_world(start=START)
    assert isinstance(world.clock, ClockPort)
    assert isinstance(world.mail, MailPort)
    assert isinstance(world.pipeline, PipelinePort)
    assert isinstance(world.calendar, CalendarPort)
    assert isinstance(world.approvals, ApprovalsPort)
    assert isinstance(world.delivery, DeliveryPort)


def test_the_mode_setting_chooses_the_adapters() -> None:
    world = build_world(Settings(_env_file=None, mode=Mode.SANDBOX))
    assert isinstance(world.mail, SandboxMail)
    with pytest.raises(NotImplementedError):
        build_world(Settings(_env_file=None, mode=Mode.SIMHOURS))


# --- clock ------------------------------------------------------------------


def test_the_clock_only_moves_when_told() -> None:
    clock = SandboxClock(START)
    assert clock.now() == START
    clock.advance(timedelta(days=2))
    assert clock.now() == START + timedelta(days=2)


def test_the_clock_never_goes_backwards() -> None:
    clock = SandboxClock(START)
    clock.set(START + timedelta(hours=3))
    clock.set(START + timedelta(hours=1))  # an event that arrived late
    assert clock.now() == START + timedelta(hours=3)
    with pytest.raises(ValueError):
        clock.advance(timedelta(seconds=-1))


def test_the_clock_refuses_a_time_without_a_zone() -> None:
    with pytest.raises(ValueError):
        SandboxClock(datetime(2027, 1, 4, 8, 0))


# --- idempotency --------------------------------------------------------------


async def test_a_repeat_with_the_same_key_sends_nothing_new() -> None:
    mail = SandboxMail()
    first = await mail.send(MAIL, idempotency_key="k1")
    second = await mail.send(MAIL, idempotency_key="k1")
    assert not first.repeat
    assert second.repeat
    assert second.ref == first.ref
    assert len(mail.sent) == 1


async def test_a_different_key_is_a_different_message() -> None:
    mail = SandboxMail()
    await mail.send(MAIL, idempotency_key="k1")
    await mail.send(MAIL, idempotency_key="k2")
    assert len(mail.sent) == 2


async def test_a_write_without_a_key_is_refused() -> None:
    with pytest.raises(PortRejected) as refused:
        await SandboxMail().send(MAIL, idempotency_key="")
    assert refused.value.code == "missing_idempotency_key"


# --- faults -------------------------------------------------------------------


async def test_unavailable_before_the_work_leaves_nothing_behind() -> None:
    mail = SandboxMail()
    mail.fail_next()
    with pytest.raises(PortUnavailable):
        await mail.send(MAIL, idempotency_key="k1")
    assert mail.sent == []

    receipt = await mail.send(MAIL, idempotency_key="k1")
    assert not receipt.repeat
    assert len(mail.sent) == 1


async def test_a_lost_answer_is_safe_to_retry_with_the_same_key() -> None:
    """The service did the work and then said "unavailable". Retrying with the
    same key must not send a second message."""
    mail = SandboxMail()
    mail.fail_next(committed=True)
    with pytest.raises(PortUnavailable):
        await mail.send(MAIL, idempotency_key="k1")
    assert len(mail.sent) == 1

    receipt = await mail.send(MAIL, idempotency_key="k1")
    assert receipt.repeat
    assert len(mail.sent) == 1


async def test_a_lost_answer_retried_with_a_new_key_sends_twice() -> None:
    """Why the key must come from the meaning of the action, never from the attempt."""
    mail = SandboxMail()
    mail.fail_next(committed=True)
    with pytest.raises(PortUnavailable):
        await mail.send(MAIL, idempotency_key="attempt-1")
    await mail.send(MAIL, idempotency_key="attempt-2")
    assert len(mail.sent) == 2


# --- each service ---------------------------------------------------------------


async def test_mail_refuses_an_undeliverable_address() -> None:
    mail = SandboxMail()
    mail.undeliverable.add(MAIL.to)
    with pytest.raises(PortRejected) as refused:
        await mail.send(MAIL, idempotency_key="k1")
    assert refused.value.code == "undeliverable"
    assert mail.sent == []


async def test_pipeline_keeps_the_latest_state_of_each_prospect() -> None:
    pipeline = SandboxPipeline()
    contacted = PipelineUpdate(
        prospect_ref="kestrel", state=PipelineState.CONTACTED, reason="first message sent"
    )
    declined = PipelineUpdate(
        prospect_ref="kestrel", state=PipelineState.DECLINED, reason="no budget this year"
    )
    await pipeline.record(contacted, idempotency_key="k1")
    await pipeline.record(declined, idempotency_key="k2")
    await pipeline.record(contacted, idempotency_key="k1")  # a late repeat changes nothing
    assert pipeline.states["kestrel"].state is PipelineState.DECLINED


async def test_calendar_books_a_slot_once() -> None:
    calendar = SandboxCalendar()
    slot = START + timedelta(days=1)
    first = CallRequest(prospect_ref="brightline", person_ref="lidya", starts_at=slot)
    other = CallRequest(prospect_ref="kestrel", person_ref="jonas", starts_at=slot)
    await calendar.book_call(first, idempotency_key="k1")
    assert (await calendar.book_call(first, idempotency_key="k1")).repeat
    with pytest.raises(PortRejected) as refused:
        await calendar.book_call(other, idempotency_key="k2")
    assert refused.value.code == "slot_taken"
    assert len(calendar.bookings) == 1


async def test_delivery_places_an_order_once_and_reports_its_state() -> None:
    delivery = SandboxDelivery()
    receipt = await delivery.submit_order(ORDER, idempotency_key="order:brightline")
    again = await delivery.submit_order(ORDER, idempotency_key="order:brightline")
    assert again.repeat and again.ref == receipt.ref
    assert len(delivery.orders) == 1

    assert (await delivery.order_status(receipt.ref)).status is OrderStatus.PLACED
    delivery.set_status(receipt.ref, OrderStatus.DELIVERED)
    assert (await delivery.order_status(receipt.ref)).status is OrderStatus.DELIVERED


async def test_an_order_whose_answer_was_lost_can_be_found_again() -> None:
    delivery = SandboxDelivery()
    delivery.fail_next(committed=True)
    with pytest.raises(PortUnavailable):
        await delivery.submit_order(ORDER, idempotency_key="order:brightline")

    ref = delivery.ref_for("order:brightline")
    assert ref is not None
    assert (await delivery.order_status(ref)).status is OrderStatus.PLACED
    assert len(delivery.orders) == 1


async def test_delivery_refuses_an_unknown_order() -> None:
    with pytest.raises(PortRejected) as refused:
        await SandboxDelivery().order_status("nope")
    assert refused.value.code == "unknown_order"

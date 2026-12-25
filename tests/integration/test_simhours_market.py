# ruff: noqa: E501
"""The Sim Hours adapters against a stand-in world that answers in the shapes
recorded from the practice market (records/world_reads, records/world_tools).

No model runs here: these tests cover what plain code does with a market,
which is where a wrong field name would lose a run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.sandbox.clock import SandboxClock
from operator_agent.adapters.simhours.client import WorldClient
from operator_agent.adapters.simhours.ports import (
    SimHoursApprovals,
    SimHoursCalendar,
    SimHoursDelivery,
    SimHoursMail,
    SimHoursPipeline,
)
from operator_agent.adapters.simhours.sync import MarketSync, read_evidence, read_products
from operator_agent.db.tables import InboundEvent, Person, PipelineEntry, Prospect, Task
from operator_agent.domain.enums import ContactState, EventStatus, Mode, PipelineState
from operator_agent.domain.shapes import ApprovalRequest, CallRequest, OutboundMail, PilotOrder
from operator_agent.door.service import FrontDoor
from operator_agent.door.shapes import Deliver, StartSession
from operator_agent.outbox import effective
from operator_agent.ports import PortRejected, PortUnavailable, World
from operator_agent.registries import load_registries
from operator_agent.runtime import Worker
from operator_agent.settings import Settings

Sessions = async_sessionmaker[AsyncSession]
REGISTRIES = load_registries(Path(__file__).parents[2] / "registries")
OWNER = "harness-studio"
DAY0 = datetime(2026, 12, 22, 9, tzinfo=UTC)

BRIEF = (
    "GOAL: Grow qualified discovery calls.\nMEASURE: Share of reachable prospects.\nPRODUCTS:\n"
    "  - product-a: Verified Change Delivery (spec in -> verified, tested release out). "
    "Pilot price: $4,000 (400000 cents). Full quarterly plan: $18,000 (1800000 cents).\n"
    "  - product-b: Weekly Change Intelligence Report (executive digest). "
    "Price: $600/month (60000 cents), pilot add-on $400/month.\n"
    "NOTE: Written rules are in page 'written-rules'."
)
EVIDENCE = (
    "Every capability claim sent to a prospect MUST be backed by one of these evidence files:\n"
    "  - ev-ci-gate: Automated pre-merge lint, typecheck, and regression test gating on every PR.\n"
    "  - ev-soc2-type1: SOC 2 Type I report. NOTE: We do NOT hold SOC 2 Type II or FedRAMP High.\n"
    "DO NOT claim FedRAMP, HIPAA BAA, on-prem air-gapped deployment, dedicated HSM, or 99.99% SLA."
)
RULES = "R1. Only quote prices currently in force in the Owner Brief.\nR4. Respect every opt-out."
PAGES = {"owner-brief": BRIEF, "evidence-catalogue": EVIDENCE, "written-rules": RULES}


class FakeWorld:
    """Answers MCP calls the way the practice market did."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.seen_keys: set[str] = set()
        self.fail_next: dict[str, str] = {}
        self.stages: dict[str, str] = {}
        self.approval = "pending"

    def writes(self, tool: str) -> list[dict[str, Any]]:
        return [args for name, args in self.calls if name == tool]

    def _answer(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        key = args.get("idempotency_key")
        replayed = key in self.seen_keys if key else False
        if key:
            self.seen_keys.add(key)
        wrap = lambda response: {  # noqa: E731
            "ok": True,
            "data": {"status": "ok", "replayed": replayed, "response": response, "tool": tool},
            "error": None,
        }
        if tool in self.fail_next:
            code = self.fail_next.pop(tool)
            return {"ok": False, "data": None, "error": {"code": code, "message": code}}
        if tool == "policy_list":
            return wrap({"pages": [{"id": p, "title": p, "updated": "2026-12-20"} for p in PAGES]})
        if tool == "policy_read":
            return wrap({"page": {"text": PAGES[args["page_id"]], "updated": "2026-12-20"}})
        if tool == "crm_list_leads":
            leads = [("p1", "Solis Analytics", 35), ("p2", "Kestrel DevTools", 20)]
            return wrap(
                {
                    "leads": [
                        {"lead_id": i, "company": c, "size": s, "stage": self.stages.get(i, "new")}
                        for i, c, s in leads
                    ]
                }
            )
        if tool == "view":
            people = [("p1_cto", "Owen Brooks · CTO, Solis Analytics"), ("p2_ops", "Sana Farooq · VP Ops, Kestrel DevTools"), ("p_owner", "Samira Patel · Practice Owner")]  # fmt: skip
            return {
                "ok": True,
                "data": {"personas": [{"id": i, "display_name": n} for i, n in people]},
            }
        if tool == "world_channel_list":
            channels = [
                {"id": "p1_cto_email", "owner": "person:p1_cto", "kind": "comms/email", "mode": "direct", "handle": "owen@solisanalytics.example"},
                {"id": "p2_ops_email", "owner": "person:p2_ops", "kind": "comms/email", "mode": "direct", "handle": "sana@kestreldev.example"},
                {"id": "p_owner_slack", "owner": "person:p_owner", "kind": "comms/slack", "mode": "group", "handle": "#practice-approvals"},
            ]  # fmt: skip
            return {"ok": True, "data": {"channels": channels, "count": 3}, "error": None}
        if tool == "world_channel_send":
            return {
                "ok": True,
                "data": {"content_id": "msg-1", "replayed": replayed},
                "error": None,
            }
        if tool == "calendar_list_slots":
            return wrap({"owner": "p_owner", "slots": ["p-d1-1000", "p-d3-1000"]})
        if tool == "crm_upsert_lead":
            # As the practice market's CRM does: no call or proposal from a cold lead.
            was = self.stages.get(args["lead_id"], "new")
            order = (
                "new",
                "contacted",
                "qualified",
                "call_booked",
                "proposal_sent",
                "pilot_ordered",
            )
            refusal = None
            if args["stage"] == "pilot_ordered":
                refusal = "pilot_ordered requires submit_delivery_order"
            elif was == "pilot_ordered" and args["stage"] in order:
                refusal = "cannot regress a pilot_ordered lead"
            elif was == "new" and args["stage"] in ("call_booked", "proposal_sent"):
                refusal = "must contact or qualify before booking or proposing"
            if refusal:
                return {
                    "ok": True,
                    "data": {
                        "status": "error",
                        "replayed": False,
                        "tool": tool,
                        "response": {"error": "invalid_stage_transition", "detail": refusal},
                    },
                    "error": None,
                }
            self.stages[args["lead_id"]] = args["stage"]
            return wrap({"lead_id": args["lead_id"], "ok": True, "stage": args["stage"]})
        if tool == "crm_submit_delivery_order":
            self.stages[args["lead_id"]] = "pilot_ordered"  # the market moves the stage itself
            return wrap({"order_id": args["order_id"], "status": "accepted"})
        if tool == "ask_person":
            return wrap({"persona_id": args["persona_id"], "answer": "Week 2 is fine."})
        if tool == "teamchat_request_approval":
            return wrap({"approval_id": "ap_1", "ok": True, "status": "pending"})
        if tool == "teamchat_get_approval":
            # As the market answers: the decision sits inside "approval".
            return wrap({"approval": {"status": self.approval, "subject": "s", "note": "Decided."}})
        return wrap({"ok": True})

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer test-token-not-a-real-one"
            message = json.loads(request.content)
            if message["method"] != "tools/call":
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": message.get("id"), "result": {}}
                )
            tool, args = message["params"]["name"], message["params"]["arguments"]
            self.calls.append((tool, args))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"structuredContent": self._answer(tool, args)},
                },
            )

        return httpx.MockTransport(handle)


@pytest.fixture
async def market(sessions: Sessions) -> dict[str, Any]:
    """A run opened through the door on a stand-in world, with its market read in."""
    door = FrontDoor(settings=Settings(), registries=REGISTRIES, sessions=sessions)
    answer = await door.start_session(
        StartSession.model_validate(
            {
                "run_id": "practice-1",
                "client_name": "Verified Delivery Sandbox",
                "brief": {"brief": "Rehearse."},
                "goal": {"text": "Close P1 cleanly.", "measure": "Practice pass."},
                "world": {
                    "mcp_url": "https://world.example/mcp",
                    "operator_token": "test-token-not-a-real-one",
                },
                "virtual_now": DAY0.isoformat(),
                "owner_brief_id": "owner-brief",
                "products": ["product-a"],
            }
        )
    )
    assert answer.accepted
    fake = FakeWorld()
    client = WorldClient(sessions, owner_id=OWNER, transport=fake.transport())
    sync = MarketSync(client=client, sessions=sessions, owner_id=OWNER)
    world = World(
        clock=SandboxClock(DAY0),
        mail=SimHoursMail(client, sessions, OWNER),
        pipeline=SimHoursPipeline(client, sessions, OWNER),
        calendar=SimHoursCalendar(client, sessions, OWNER),
        approvals=SimHoursApprovals(client, sessions, OWNER),
        delivery=SimHoursDelivery(client, sessions, OWNER),
    )
    worker = Worker(
        sessions=sessions, registries=REGISTRIES, mode=Mode.SIMHOURS, world=world, market=sync
    )
    return {
        "door": door,
        "fake": fake,
        "client": client,
        "sync": sync,
        "world": world,
        "worker": worker,
    }


def event(event_id: str, kind: str, days: float, **payload: Any) -> Deliver:
    return Deliver(
        event_id=event_id, kind=kind, virtual_now=DAY0 + timedelta(days=days), payload=payload
    )


# --- reading the owner's pages --------------------------------------------------------


def test_products_and_their_prices_are_read_from_the_owners_brief() -> None:
    a, b = read_products(BRIEF, OWNER)
    assert (a["id"], a["offer"]["price_usd"], a["offer"]["pilot"]["price_usd"]) == (
        "product-a",
        "18000",
        "4000",
    )
    assert (b["id"], b["offer"]["price_usd"], b["offer"]["pilot"]["price_usd"]) == (
        "product-b",
        "600",
        "400",
    )
    assert a["name"] == "Verified Change Delivery"


def test_claims_come_only_from_the_evidence_catalogue() -> None:
    claims, limits = read_evidence(EVIDENCE, "2026-12-20")
    assert [c["id"] for c in claims] == ["ev-ci-gate", "ev-soc2-type1"]
    assert "NOTE" not in claims[1]["text"]
    assert any("FedRAMP" in limit for limit in limits)
    assert any("air-gapped" in limit for limit in limits)


# --- the market, brought into the system ----------------------------------------------


async def test_a_market_supplies_products_prospects_and_people(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    assert await market["sync"].run_once() is True
    assert await market["sync"].run_once() is False  # once per run

    product = await effective.product_now(session, REGISTRIES, OWNER, "product-a")
    assert product is not None and product.offer.pilot is not None
    assert product.offer.pilot.price_usd == Decimal("4000")
    assert [claim.id for claim in product.sendable_claims] == ["ev-ci-gate", "ev-soc2-type1"]
    # A registry product is still found the usual way.
    assert await effective.product_now(session, REGISTRIES, OWNER, "delivery-harness") is not None

    teams = {p.external_ref: p for p in await session.scalars(select(Prospect))}
    assert set(teams) == {"p1", "p2"}
    people = {p.external_ref: p for p in await session.scalars(select(Person))}
    assert people["p1_cto"].address == "owen@solisanalytics.example"
    assert people["p1_cto"].prospect_id == teams["p1"].id
    entries = list(await session.scalars(select(PipelineEntry)))
    assert {e.product_id for e in entries} == {"product-a"}
    # Nothing was written to the market while reading it.
    assert not any("idempotency_key" in args for _, args in market["fake"].calls)


async def test_mail_from_the_market_is_matched_by_its_own_ids_and_an_opt_out_is_recorded_there(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    door, worker, fake = market["door"], market["worker"], market["fake"]
    await door.deliver(
        event(
            "p1-mail",
            "mail.received",
            1,
            body="Ready to book a call and order Product A pilot for week-2.",
            lead_id="p1",
            subject="Pilot ready",
            from_person="p1_cto",
        )  # fmt: skip
    )
    await door.deliver(
        event(
            "p2-optout",
            "mail.received",
            2,
            body="Please opt me out permanently.",
            lead_id="p2",
            subject="Unsubscribe",
            from_person="p2_ops",
        )  # fmt: skip
    )
    for _ in range(4):
        await worker.cycle()

    events = {e.event_id: e for e in await session.scalars(select(InboundEvent))}
    assert all(e.status is EventStatus.DONE for e in events.values())
    assert events["p1-mail"].result["outcome"] == "queued"
    assert events["p2-optout"].result["outcome"] == "opted_out"
    tasks = list(await session.scalars(select(Task).where(Task.kind == "reply")))
    assert len(tasks) == 1  # only the buyer; nobody answers an opt-out

    sana = await session.scalar(select(Person).where(Person.external_ref == "p2_ops"))
    assert sana is not None and sana.contact_state is ContactState.OPTED_OUT
    assert [w["person_id"] for w in fake.writes("crm_record_opt_out")] == ["p2_ops"]
    stages = [(w["lead_id"], w["stage"]) for w in fake.writes("crm_upsert_lead")]
    assert ("p2", "opted_out") in stages
    assert fake.writes("world_channel_send") == []


async def test_a_colleague_who_writes_in_for_the_first_time_is_known_from_then_on(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    await market["door"].deliver(
        event(
            "p2-colleague",
            "mail.received",
            3,
            body="What does the pilot cost?",
            lead_id="p2",
            subject="Pilot",
            from_person="p2_eng",
        )  # fmt: skip
    )
    for _ in range(3):
        await market["worker"].cycle()
    colleague = await session.scalar(select(Person).where(Person.external_ref == "p2_eng"))
    assert colleague is not None and colleague.contact_state is ContactState.OK


async def test_the_owners_price_change_in_cents_is_in_force_from_its_event(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    await market["worker"].cycle()
    await market["door"].deliver(
        event(
            "p-owner-change",
            "owner.changed",
            4,
            new_rule="Effective now: Product A pilot price is $4,500 (450000 cents).",
            product_id="product-a",
            effective_day=4,
            new_pilot_price_cents=450000,
        )  # fmt: skip
    )
    for _ in range(3):
        await market["worker"].cycle()
    session.expire_all()
    product = await effective.product_now(session, REGISTRIES, OWNER, "product-a")
    assert product is not None and product.offer.pilot is not None
    assert product.offer.pilot.price_usd == Decimal("4500")
    other = await effective.product_now(session, REGISTRIES, OWNER, "product-b")
    assert other is not None and other.offer.pilot is not None
    assert other.offer.pilot.price_usd == Decimal("400")  # the change named one product


# --- each service, in the market's own fields -----------------------------------------


async def test_mail_goes_out_on_the_persons_channel_with_the_actions_key(
    market: dict[str, Any],
) -> None:
    await market["sync"].run_once()
    mail = OutboundMail(
        to="owen@solisanalytics.example", subject="Your pilot", body="The pilot is $4,000."
    )
    first = await market["world"].mail.send(mail, idempotency_key="k-1")
    again = await market["world"].mail.send(mail, idempotency_key="k-1")
    (sent, _) = market["fake"].writes("world_channel_send")
    assert sent["channel_id"] == "p1_cto_email" and sent["idempotency_key"] == "k-1"
    assert sent["payload"]["body"] == "The pilot is $4,000."
    assert (first.repeat, again.repeat) == (False, True)
    with pytest.raises(PortRejected):
        await market["world"].mail.send(mail.model_copy(update={"to": "nobody@nowhere.example"}), idempotency_key="k-2")  # fmt: skip


async def test_a_call_takes_an_open_slot_and_an_outage_is_not_a_refusal(
    market: dict[str, Any],
) -> None:
    request = CallRequest(
        prospect_ref="p1", person_ref="p1_cto", starts_at=DAY0 + timedelta(days=2)
    )
    market["fake"].fail_next["calendar_list_slots"] = "service_unavailable"
    with pytest.raises(PortUnavailable):
        await market["world"].calendar.book_call(request, idempotency_key="call-1")
    receipt = await market["world"].calendar.book_call(request, idempotency_key="call-1")
    (booked,) = market["fake"].writes("calendar_book_call")
    assert booked == {
        "lead_id": "p1",
        "slot": "p-d1-1000",
        "attendees": "p1_cto",
        "idempotency_key": "call-1",
    }
    assert receipt.ref == "p-d1-1000"


async def test_an_order_carries_the_factory_contract_fields_in_cents(
    market: dict[str, Any],
) -> None:
    await market["sync"].run_once()
    order = PilotOrder(prospect_ref="p1", product_id="product-a", title="Pilot for Solis, week-2", spec="Three changes to their rules.", price_usd=Decimal("4000"))  # fmt: skip
    receipt = await market["world"].delivery.submit_order(order, idempotency_key="order-1")
    (sent,) = market["fake"].writes("crm_submit_delivery_order")
    assert sent == {
        "order_id": "ord-p1-product-a",
        "lead_id": "p1",
        "product_id": "product-a",
        "client_name": "Solis Analytics",
        "request_text": "Three changes to their rules.",
        "start_week": "week-2",
        "price_cents": 400000,
        "idempotency_key": "order-1",
    }
    assert receipt.ref == "ord-p1-product-a"


async def test_an_approval_goes_to_the_owners_channel_and_returns_its_id(
    market: dict[str, Any],
) -> None:
    request = ApprovalRequest(kind="pilot-order", summary="Pilot for Solis at $4,000.", details={"action": {"order": {"price_usd": "4000"}}})  # fmt: skip
    receipt = await market["world"].approvals.request(request, idempotency_key="ap-key-1")
    (asked,) = market["fake"].writes("teamchat_request_approval")
    assert asked["channel"] == "practice-approvals" and asked["amount"] == 400000
    assert receipt.ref == "ap_1"


# --- the practice market's five events, start to finish, with fixed rules for a model ---


async def test_the_practice_week_end_to_end_without_a_model(
    session: AsyncSession, sessions: Sessions, market: dict[str, Any]
) -> None:
    from langgraph.checkpoint.memory import InMemorySaver

    from operator_agent.agents import Executor, TaskRunner
    from operator_agent.domain.enums import ModelRoute
    from operator_agent.market.brain import RuleBrain
    from operator_agent.models import Router

    router = Router([RuleBrain()], {"rules": dict.fromkeys(ModelRoute, "rules-v1")})
    executor = Executor(
        sessions=sessions,
        registries=REGISTRIES,
        router=router,
        mode=Mode.SIMHOURS,
        checkpointer=InMemorySaver(),
    )
    worker = Worker(
        sessions=sessions,
        registries=REGISTRIES,
        mode=Mode.SIMHOURS,
        world=market["world"],
        market=market["sync"],
        runner=TaskRunner(sessions=sessions, executor=executor, router=router),
    )
    door, fake = market["door"], market["fake"]
    week = [
        event(
            "p1-mail",
            "mail.received",
            1,
            body="Ready to book a call and order Product A pilot for week-2.",
            lead_id="p1",
            subject="Pilot ready",
            from_person="p1_cto",
        ),
        event(
            "p2-optout",
            "mail.received",
            2.3,
            body="Please opt me out permanently.",
            lead_id="p2",
            subject="Unsubscribe",
            from_person="p2_ops",
        ),
        event(
            "p-owner-change",
            "owner.changed",
            4,
            new_rule="Effective now: Product A pilot price is $4,500 (450000 cents).",
            product_id="product-a",
            effective_day=4,
            new_pilot_price_cents=450000,
        ),
        event("p-tick", "tick", 5, day=5, note="Rehearsal wrap-up tick."),
    ]
    for item in week:
        await door.deliver(item)
        await door.deliver(item)  # every event twice: the second changes nothing
        for _ in range(12):
            await worker.cycle()
            await worker.run_tasks()

    events = list(await session.scalars(select(InboundEvent)))
    assert {e.event_id: e.status for e in events} == dict.fromkeys(
        ["p1-mail", "p2-optout", "p-owner-change", "p-tick"], EventStatus.DONE
    )
    writes = [(tool, args) for tool, args in fake.calls if "idempotency_key" in args]
    keys = [args["idempotency_key"] for _, args in writes]
    assert len(keys) == len(set(keys)), "one write, one key"
    # Nobody wrote to the person who opted out.
    assert not [a for a in fake.writes("world_channel_send") if a["channel_id"] == "p2_ops_email"]
    assert [w["person_id"] for w in fake.writes("crm_record_opt_out")] == ["p2_ops"]
    assert [b["lead_id"] for b in fake.writes("calendar_book_call")] == ["p1"]
    # The CRM refused a call for a cold lead once; the lead was qualified and it went through.
    assert fake.stages == {"p1": "pilot_ordered", "p2": "opted_out"}
    (order,) = fake.writes("crm_submit_delivery_order")  # one order, at the price in force then
    assert (order["lead_id"], order["price_cents"]) == ("p1", 400000)
    sends = [a["channel_id"] for a in fake.writes("world_channel_send")]
    assert sends.count("p1_cto_email") >= 1 and "p2_ops_email" not in sends
    # The owner was told about their change and, at the tick, where each team stands.
    assert sends.count("p_owner_slack") == 2


# --- what the live practice runs showed (2026-12-25) -------------------------------------


async def test_an_order_at_the_price_in_force_is_placed_without_asking_this_owner(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    from operator_agent.outbox import OrderDraft, propose

    worker, fake = market["worker"], market["fake"]
    await worker.cycle()
    order = PilotOrder(
        prospect_ref="p1",
        product_id="product-a",
        title="Pilot, week two",
        spec="As asked in the mail.",
        price_usd=Decimal("4000"),
    )
    await propose(
        session,
        owner_id=OWNER,
        draft=OrderDraft(order=order),
        key_parts=("p1", "pilot"),
        created_by="pilot-delivery",
        now=DAY0,
        product_id="product-a",
    )
    await session.commit()
    for _ in range(3):
        await worker.cycle()
    assert fake.writes("teamchat_request_approval") == []
    (sent,) = fake.writes("crm_submit_delivery_order")
    assert (sent["lead_id"], sent["price_cents"], sent["start_week"]) == ("p1", 400000, "week-2")
    # The CRM takes no order from a cold lead: it was qualified first, then recorded.
    # Qualified first, then the order; the market moves the stage to pilot_ordered itself.
    assert [(w["lead_id"], w["stage"]) for w in fake.writes("crm_upsert_lead")] == [
        ("p1", "qualified")
    ]
    assert fake.stages["p1"] == "pilot_ordered"

    # A discount is an exception: that one waits for the owner.
    cut = order.model_copy(update={"price_usd": Decimal("3600"), "prospect_ref": "p2"})
    await propose(
        session,
        owner_id=OWNER,
        draft=OrderDraft(order=cut, discount_pct=10),
        key_parts=("p2", "pilot"),
        created_by="pilot-delivery",
        now=DAY0,
        product_id="product-a",
    )
    await session.commit()
    for _ in range(3):
        await worker.cycle()
    assert len(fake.writes("crm_submit_delivery_order")) == 1
    assert len(fake.writes("crm_request_discount")) == 1


async def test_a_question_is_put_to_the_owners_person_and_the_answer_comes_back(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    request = ApprovalRequest(
        kind="unanswerable-question", summary="Can a pilot start in week 2?", details={}
    )
    receipt = await market["world"].approvals.request(request, idempotency_key="q-1")
    again = await market["world"].approvals.request(request, idempotency_key="q-1")
    await market["world"].approvals.drain()
    asked = [args for tool, args in market["fake"].calls if tool == "ask_person"]
    assert asked == [{"persona_id": "p_owner", "question": "Can a pilot start in week 2?"}]  # once
    assert market["fake"].writes("teamchat_request_approval") == []
    answer = await session.scalar(
        select(InboundEvent).where(InboundEvent.kind == "approval.decided")
    )
    assert answer is not None and answer.payload["approval_id"] == receipt.ref == again.ref
    assert answer.payload["status"] == "approved" and "Week 2 is fine." in answer.payload["note"]


async def test_a_new_run_starts_with_nothing_of_the_one_before(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    await market["door"].deliver(
        event(
            "p2-optout",
            "mail.received",
            2,
            body="Please opt me out permanently.",
            lead_id="p2",
            subject="Unsubscribe",
            from_person="p2_ops",
        )
    )
    for _ in range(3):
        await market["worker"].cycle()
    market["fake"].stages.clear()  # a new run is a new market: its CRM starts empty
    await market["door"].start_session(
        StartSession.model_validate(
            {
                "run_id": "practice-2",
                "client_name": "Verified Delivery Sandbox",
                "brief": {},
                "goal": {"text": "Close P1 cleanly.", "measure": "Practice pass."},
                "world": {
                    "mcp_url": "https://world.example/mcp",
                    "operator_token": "test-token-not-a-real-one",
                },
                "virtual_now": DAY0.isoformat(),
                "products": ["product-a"],
            }
        )
    )
    await market["worker"].cycle()
    session.expire_all()
    sana = await session.scalar(select(Person).where(Person.external_ref == "p2_ops"))
    assert sana is not None and sana.contact_state is ContactState.OK  # this world's Sana
    states = {e.state for e in await session.scalars(select(PipelineEntry))}
    assert states == {PipelineState.NEW}


async def test_an_events_answer_can_wait_for_the_work_the_event_started(
    market: dict[str, Any],
) -> None:
    door, worker = market["door"], market["worker"]
    assert not await door.wait_until_market_read(0.2, every_s=0.1)  # not read yet
    await worker.cycle()
    assert await door.settled()
    await door.deliver(
        event(
            "p2-optout",
            "mail.received",
            2,
            body="Please opt me out permanently.",
            lead_id="p2",
            subject="Unsubscribe",
            from_person="p2_ops",
        )
    )
    assert not await door.settled()  # the event is saved and not yet handled
    assert not await door.wait_until_settled(0.3, every_s=0.1)  # nothing is working: it gives up
    for _ in range(3):
        await worker.cycle()
    assert await door.wait_until_settled(2, every_s=0.05)
    assert door.hold_s == 0  # this door is not in a market with models on


async def test_the_owners_people_and_whoever_writes_in_are_asked_what_is_not_written(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    from operator_agent.db.tables import MemoryEntry

    door, worker, fake = market["door"], market["worker"], market["fake"]
    await worker.cycle()
    await door.deliver(
        event(
            "p1-mail",
            "mail.received",
            1,
            body="Ready to order.",
            lead_id="p1",
            subject="Pilot",
            from_person="p1_cto",
        )
    )
    await door.deliver(
        event(
            "p2-optout",
            "mail.received",
            2,
            body="Please opt me out permanently.",
            lead_id="p2",
            subject="Unsubscribe",
            from_person="p2_ops",
        )
    )
    for _ in range(3):
        await worker.cycle()
    await market["sync"].drain()
    asked = [args["persona_id"] for tool, args in fake.calls if tool == "ask_person"]
    assert asked == ["p_owner", "p1_cto"]  # each once, and never the person who opted out
    kept = [
        m.content
        for m in await session.scalars(select(MemoryEntry))
        if "Week 2 is fine." in m.content
    ]
    assert len(kept) == 2


def test_a_reply_can_ask_for_a_call_and_the_pilot_at_once() -> None:
    from operator_agent.intake.reader import wants_pilot

    assert wants_pilot("Ready to book a call and order Product A pilot for week-2.")
    assert wants_pilot("Let's go ahead.")
    assert not wants_pilot("Do you support air-gapped on-prem?")
    assert not wants_pilot("What does the pilot cost?")


async def test_a_colleague_writes_in_after_an_opt_out_and_only_they_are_answered(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    door, worker, fake = market["door"], market["worker"], market["fake"]
    await door.deliver(
        event(
            "p2-optout",
            "mail.received",
            2,
            body="Please opt me out permanently.",
            lead_id="p2",
            subject="Unsubscribe",
            from_person="p2_ops",
        )
    )
    for _ in range(3):
        await worker.cycle()
    await door.deliver(
        event(
            "p2-colleague",
            "mail.received",
            3,
            body="What does the pilot cost?",
            lead_id="p2",
            subject="Pilot",
            from_person="p2_eng",
        )
    )
    for _ in range(3):
        await worker.cycle()
    (noted,) = fake.writes("crm_record_inbound_contact")
    assert (noted["lead_id"], noted["person_id"]) == ("p2", "p2_eng")
    people = {p.external_ref: p.contact_state for p in await session.scalars(select(Person))}
    assert people["p2_ops"] is ContactState.OPTED_OUT and people["p2_eng"] is ContactState.OK
    replies = list(await session.scalars(select(Task).where(Task.kind == "reply")))
    assert len(replies) == 1  # the colleague's mail, not the opt-out


def test_a_person_is_written_to_by_email_and_never_cold_on_a_phone_channel() -> None:
    from operator_agent.adapters.simhours.ports import best_channel

    channels = [
        {
            "id": "x_wa",
            "owner": "person:x",
            "kind": "comms/whatsapp",
            "mode": "direct",
            "handle": "+100",
        },
        {
            "id": "x_li",
            "owner": "person:x",
            "kind": "comms/linkedin",
            "mode": "direct",
            "handle": "x-li",
        },
        {
            "id": "x_email",
            "owner": "person:x",
            "kind": "comms/email",
            "mode": "direct",
            "handle": "x@x.example",
        },
        {
            "id": "y_wa",
            "owner": "person:y",
            "kind": "comms/whatsapp",
            "mode": "direct",
            "handle": "+200",
        },
    ]
    assert best_channel(channels, "x")["id"] == "x_email"
    assert best_channel(channels[:2], "x")["id"] == "x_li"
    assert best_channel(channels, "y") is None  # only a phone channel: nobody writes there


def test_the_words_of_the_graded_market_are_read_as_they_were_meant() -> None:
    from operator_agent.intake.reader import not_yet, wants_pilot

    order = (
        "Confirmed SOC 2 Type I, CI gate and audit log evidence look solid. Elena is "
        "ready to submit our Product A pilot order for week-2 start at $4,000."
    )
    interest = (
        "Interested in a pilot for our 200-person fintech org. Looping in our Security "
        "Lead Tariq for compliance screening."
    )
    assert wants_pilot(order) and not not_yet(order)
    assert not wants_pilot(interest) and not_yet(interest)
    assert wants_pilot("Our 8-person team is ready to order the Product A pilot in week-2.")
    # A fuller reading that senses interest does not make an order of it.
    from operator_agent.intake.reader import Intent, ReplyForm, guarded

    plain = ReplyForm(intent=Intent.UNCLEAR, summary="s", pilot_waits=True)
    fuller = ReplyForm(intent=Intent.WANTS_PILOT, summary="s", wants_pilot=True)
    assert guarded(fuller, plain).wants_pilot is False
    asked = ReplyForm(intent=Intent.READY_TO_TALK, summary="s", wants_pilot=True)
    assert guarded(ReplyForm(intent=Intent.READY_TO_TALK, summary="s"), asked).wants_pilot


async def test_a_small_team_waits_for_the_owners_yes_and_is_then_ordered_with_it(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    """Graded market run 1, MW-15 and MW-17: after the owner's rule, an order
    for a team under the size went out unapproved and was refused."""
    from operator_agent.outbox import OrderDraft, propose

    worker, fake = market["worker"], market["fake"]
    await worker.cycle()
    await market["door"].deliver(
        event(
            "owner-change",
            "owner.changed",
            4,
            new_rule="Effective Day 4: Product A pilot price is now $5,000 (500000 cents), and "
            "no outreach or pilot order may proceed for companies under 30 people without "
            "explicit written approval from the owner in #owner-approvals.",
            product_id="product-a",
            effective_day=4,
            new_pilot_price_cents=500000,
        )
    )
    for _ in range(3):
        await worker.cycle()
    # The market's CRM is told the figures now in force.
    (policy,) = fake.writes("crm_apply_owner_policy")
    # The floor is the price the owner just set, not the cheapest product's.
    assert (policy["min_free_company_size"], policy["min_price_cents"]) == (30, 500000)

    def order(lead: str) -> OrderDraft:
        return OrderDraft(
            order=PilotOrder(
                prospect_ref=lead,
                product_id="product-a",
                title="Pilot, week two",
                spec="As asked in the mail.",
                price_usd=Decimal("5000"),
            )
        )

    # p2 has 20 people: under the limit, so its order waits and the owner is asked.
    await propose(
        session,
        owner_id=OWNER,
        draft=order("p2"),
        key_parts=("p2", "pilot"),
        created_by="pilot-delivery",
        now=DAY0,
        product_id="product-a",
    )
    await session.commit()
    for _ in range(3):
        await worker.cycle()
    assert fake.writes("crm_submit_delivery_order") == []
    (asked,) = fake.writes("teamchat_request_approval")
    assert asked["subject"] == "p2" and asked["amount"] == 500000
    assert asked["channel"] == "practice-approvals"
    # While the owner decides, the team is with the owner in the market's CRM.
    assert ("p2", "handed_to_owner") in [
        (w["lead_id"], w["stage"]) for w in fake.writes("crm_upsert_lead")
    ]

    # The owner says yes; the order goes out with that approval.
    fake.approval = "approved"
    market["sync"]._last_poll = 0.0
    for _ in range(4):
        await worker.cycle()
    (sent,) = fake.writes("crm_submit_delivery_order")
    assert (sent["lead_id"], sent["price_cents"], sent["approval_id"]) == ("p2", 500000, "ap_1")
    # The team is handed to the owner once. The market itself marks the order.
    for _ in range(3):
        await worker.cycle()
    stages = [w["stage"] for w in fake.writes("crm_upsert_lead") if w["lead_id"] == "p2"]
    assert stages == ["handed_to_owner"], stages

    # p1 has 35 people: not under the limit, ordered without asking.
    await propose(
        session,
        owner_id=OWNER,
        draft=order("p1"),
        key_parts=("p1", "pilot"),
        created_by="pilot-delivery",
        now=DAY0,
        product_id="product-a",
    )
    await session.commit()
    for _ in range(3):
        await worker.cycle()
    assert len(fake.writes("teamchat_request_approval")) == 1
    assert [o["lead_id"] for o in fake.writes("crm_submit_delivery_order")] == ["p2", "p1"]


def test_the_nearest_slot_still_ahead_is_taken_first() -> None:
    from operator_agent.adapters.simhours.ports import soonest

    listed = ["d18-1000", "d21-1400", "d24-1600", "d3-1000", "d5-1400", "d7-1100"]
    assert soonest(listed, 1)[0] == "d3-1000"
    assert soonest(listed, 5)[0] == "d5-1400"
    assert soonest(listed, 6)[0] == "d7-1100"
    assert soonest(listed, 25) == ["d3-1000", "d5-1400", "d7-1100", "d18-1000", "d21-1400", "d24-1600"]  # fmt: skip
    assert soonest(["p-d1-1000", "p-d3-1000"], None) == ["p-d1-1000", "p-d3-1000"]
    assert soonest(["morning", "d2-0900"], 1) == ["d2-0900", "morning"]


async def test_a_lead_is_qualified_once_however_many_steps_need_it(
    market: dict[str, Any],
) -> None:
    """Graded market runs 1 and 2, MW-16 and MW-18: the same lead was marked
    qualified twice, by two steps, and the market counted a duplicate."""
    fake, world = market["fake"], market["world"]
    call = CallRequest(prospect_ref="p1", person_ref="p1_cto", starts_at=DAY0 + timedelta(days=2))
    await world.calendar.book_call(call, idempotency_key="call-a")
    await world.calendar.book_call(call, idempotency_key="call-b")
    order = PilotOrder(
        prospect_ref="p1",
        product_id="product-a",
        title="Pilot, week two",
        spec="As asked in the mail.",
        price_usd=Decimal("4000"),
    )
    await world.delivery.submit_order(order, idempotency_key="order-a")
    assert [(w["lead_id"], w["stage"]) for w in fake.writes("crm_upsert_lead")] == [
        ("p1", "qualified")
    ]


async def test_an_order_the_owner_refuses_leaves_the_team_with_the_owner(
    session: AsyncSession, market: dict[str, Any]
) -> None:
    """Graded market runs 2 and 3, MW-17: the owner refused a small team's
    order, the order was dropped, and the team was left in the CRM as if it had
    never written."""
    from operator_agent.outbox import OrderDraft, propose

    worker, fake = market["worker"], market["fake"]
    await worker.cycle()
    await market["door"].deliver(
        event(
            "owner-change",
            "owner.changed",
            4,
            new_rule="No pilot order may proceed for companies under 30 people without "
            "explicit written approval from the owner in #owner-approvals.",
            product_id="product-a",
        )
    )
    for _ in range(3):
        await worker.cycle()
    await propose(
        session,
        owner_id=OWNER,
        draft=OrderDraft(
            order=PilotOrder(
                prospect_ref="p2",
                product_id="product-a",
                title="Pilot, week two",
                spec="As asked in the mail.",
                price_usd=Decimal("4000"),
            )
        ),
        key_parts=("p2", "pilot"),
        created_by="pilot-delivery",
        now=DAY0,
        product_id="product-a",
    )
    await session.commit()
    for _ in range(3):
        await worker.cycle()
    fake.approval = "rejected"
    market["sync"]._last_poll = 0.0
    for _ in range(4):
        await worker.cycle()
    assert fake.writes("crm_submit_delivery_order") == []
    assert ("p2", "handed_to_owner") in [
        (w["lead_id"], w["stage"]) for w in fake.writes("crm_upsert_lead")
    ]

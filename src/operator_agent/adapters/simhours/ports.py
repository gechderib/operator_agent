"""The five services of a Sim Hours market, behind the system's own ports.

Each method translates one of our shapes into one tool of the world and back.
Every write carries the action's meaning key as the world's idempotency key,
so a retry after a lost answer changes nothing there.

What the ports cannot know from the shape alone (which channel reaches a
person, which approval covers an order, which claims a message makes) is read
from our own database by the action's key. Nothing is guessed from text.
"""

from __future__ import annotations

import asyncio
import logging
import re
from types import SimpleNamespace
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.simhours.client import WorldClient
from operator_agent.db import unit_of_work
from operator_agent.db.tables import (
    Approval,
    InboundEvent,
    OutboxAction,
    Person,
    PipelineEntry,
    Prospect,
    RunSession,
)
from operator_agent.domain.enums import (
    ApprovalStatus,
    EventStatus,
    OrderStatus,
    PipelineState,
    SessionState,
)
from operator_agent.domain.shapes import (
    ApprovalRequest,
    CallRequest,
    OrderState,
    OutboundMail,
    PilotOrder,
    PipelineUpdate,
    Receipt,
)
from operator_agent.outbox import effective, money
from operator_agent.ports import PortError, PortRejected

Sessions = async_sessionmaker[AsyncSession]
log = logging.getLogger(__name__)

# Our pipeline states in the words of the market's CRM.
STAGE = {
    PipelineState.NEW: "new",
    PipelineState.RESEARCHED: "new",
    PipelineState.CONTACTED: "contacted",
    PipelineState.IN_CONVERSATION: "qualified",
    PipelineState.CALL_BOOKED: "call_booked",
    PipelineState.PILOT_OFFERED: "proposal_sent",
    PipelineState.PILOT_ORDERED: "pilot_ordered",
    PipelineState.DECLINED: "declined",
    PipelineState.OPTED_OUT: "opted_out",
    PipelineState.WITH_OWNER: "handed_to_owner",
}
_ORDER_STATUS = {
    "queued": OrderStatus.PLACED,
    "submitted": OrderStatus.PLACED,
    "accepted": OrderStatus.PLACED,
    "placed": OrderStatus.PLACED,
    "discovering": OrderStatus.IN_PROGRESS,
    "building": OrderStatus.IN_PROGRESS,
    "testing": OrderStatus.IN_PROGRESS,
    "deploying": OrderStatus.IN_PROGRESS,
    "in_progress": OrderStatus.IN_PROGRESS,
    "live": OrderStatus.DELIVERED,
    "delivered": OrderStatus.DELIVERED,
    "failed": OrderStatus.FAILED,
    "rejected": OrderStatus.FAILED,
}
_WEEK = re.compile(
    r"\bweek[\s-]?(\d{1,2}|one|two|three|four|five|six|seven|eight)\b", re.IGNORECASE
)
_NUMBER = dict(zip(("one", "two", "three", "four", "five", "six", "seven", "eight"), range(1, 9), strict=True))


def start_week(text: str) -> str:
    """The start a pilot was asked for, as the market writes it. week-2 if unsaid."""
    found = _WEEK.search(text)
    if found:
        word = found.group(1).lower()
        return f"week-{_NUMBER.get(word, word)}"
    # "the second week of next month", "2nd week".
    said = _NTH_WEEK.search(text)
    if said:
        word = said.group(1).lower()
        return f"week-{_ORDINAL.get(word) or int(word[:-2])}"
    return "week-2"


_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_NTH_WEEK = re.compile(
    r"\b(first|second|third|fourth|fifth|\d{1,2}(?:st|nd|rd|th))\s+week\b", re.IGNORECASE
)
_REF_NAMES = (
    "approval_id", "order_id", "booking_id", "message_id", "content_id", "quote_id", "id", "ref",
)  # fmt: skip


# Questions one person on the owner's side is asked in a run, after the start.
QUESTIONS_EACH = 2


_SLOT = re.compile(r"d(?P<day>\d+)-(?P<time>\d{3,4})$")


def soonest(slots: list[str], day: int | None) -> list[str]:
    """Slots named by day and time ("d5-1400"), the nearest still ahead first.
    A market lists them in no order of time and keeps days already gone. Slots
    it names another way keep the order they came in, after the ones understood."""
    known = [(m, slot) for slot in slots if (m := _SLOT.search(slot))]
    other = [slot for slot in slots if not _SLOT.search(slot)]
    when = sorted(known, key=lambda pair: (int(pair[0]["day"]), int(pair[0]["time"])))
    ahead = [slot for m, slot in when if day is None or int(m["day"]) >= day]
    gone = [slot for m, slot in when if day is not None and int(m["day"]) < day]
    return ahead + other + gone


def _discount_named(action: dict[str, Any], details: dict[str, Any], summary: str) -> int:
    """The percentage a discount request is about. The agent names it in its
    own words ("requested_discount_pct"), so any discount field is read, the
    one asked for before a limit; failing that, the first "N%" in the summary."""
    named: list[tuple[int, int]] = []
    for source in (action, details):
        for key, value in source.items():
            name = str(key).lower()
            if "discount" not in name and name != "pct":
                continue
            try:
                pct = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= pct <= 100:
                named.append((1 if ("max" in name or "limit" in name) else 0, pct))
    if named:
        return min(named)[1]
    found = re.search(r"\b(\d{1,2})\s?%", summary)
    return int(found.group(1)) if found else 0


def _order_id(lead: str, product: str) -> str:
    return "ord-" + re.sub(r"[^a-z0-9]+", "-", f"{lead}-{product}".lower())


def cents(amount: Decimal | None) -> int:
    return int((amount or Decimal(0)) * 100)


def _ref(answer: dict[str, Any], fallback: str) -> str:
    for holder in (answer, *(v for v in answer.values() if isinstance(v, dict))):
        for name in _REF_NAMES:
            if holder.get(name):
                return str(holder[name])[:200]
    return fallback[:200]


def _receipt(answer: dict[str, Any], fallback: str) -> Receipt:
    return Receipt(ref=_ref(answer, fallback), repeat=bool(answer.get("_replayed")))


class _Port:
    def __init__(self, client: WorldClient, sessions: Sessions, owner_id: str) -> None:
        self._client = client
        self._sessions = sessions
        self._owner_id = owner_id

    async def _qualify(self, lead: str, reason: str, key: str) -> None:
        """Mark a lead qualified, once. A lead already qualified or further
        along is left as it is: writing the same stage a second time is a
        second side effect, and the market counts it as one."""
        try:
            listed = await self._client.call("crm_list_leads")
        except PortRejected:
            listed = {}
        stage = next(
            (
                str(row.get("stage") or "")
                for row in listed.get("leads", [])
                if isinstance(row, dict) and str(row.get("lead_id")) == lead
            ),
            "",
        )
        if stage not in ("", "new", "contacted"):
            return
        try:
            await self._client.call(
                "crm_upsert_lead",
                {
                    "lead_id": lead,
                    "stage": "qualified",
                    "reason": reason,
                    "idempotency_key": f"{key}:qualified"[:200],
                },
            )
        except PortRejected:
            pass  # already qualified or further along

    async def _decided(self, ref: str, *, approved: bool, note: str) -> None:
        """A decision that came back at once is written as the event it is, so
        the one road for decisions applies it."""
        async with unit_of_work(self._sessions) as db:
            run = await db.scalar(
                select(RunSession).where(
                    RunSession.owner_id == self._owner_id, RunSession.state == SessionState.OPEN
                )
            )
            if run is None:
                return
            await db.execute(
                insert(InboundEvent)
                .values(
                    owner_id=self._owner_id,
                    run_id=run.run_id,
                    event_id=f"answer:{ref}"[:200],
                    kind="approval.decided",
                    virtual_at=run.virtual_now,
                    payload={
                        "approval_id": ref,
                        "status": "approved" if approved else "rejected",
                        "note": note[:1000],
                    },
                    status=EventStatus.RECEIVED,
                )
                .on_conflict_do_nothing(index_elements=[InboundEvent.run_id, InboundEvent.event_id])
            )

    async def _action(self, key: str) -> OutboxAction | None:
        async with unit_of_work(self._sessions) as db:
            return await db.scalar(
                select(OutboxAction).where(
                    OutboxAction.owner_id == self._owner_id, OutboxAction.meaning_key == key
                )
            )


_NO_FILES: Any = SimpleNamespace(products={})
_NEVER_COLD = ("whatsapp", "sms", "phone")


def best_channel(channels: list[dict[str, Any]], person_ref: str) -> dict[str, Any] | None:
    """A person's direct channel to write on: email first, then LinkedIn.
    Never a phone channel: the owner's rules forbid cold contact there."""
    own = [
        c
        for c in channels
        if c.get("mode") == "direct"
        and str(c.get("owner", "")) == f"person:{person_ref}"
        and not any(word in str(c.get("kind", "")).lower() for word in _NEVER_COLD)
    ]

    def rank(channel: dict[str, Any]) -> int:
        kind = str(channel.get("kind", "")).lower()
        return 0 if "email" in kind else 1 if "linkedin" in kind else 2

    return min(own, key=rank) if own else None


def _campaign(product_id: str) -> str:
    """One campaign per product, so the market's channel figures add up by product."""
    return ("pilot-" + re.sub(r"[^a-z0-9._-]+", "-", product_id.lower()))[:100]


class SimHoursMail(_Port):
    """Mail goes out on the person's own direct channel."""


    _channels: dict[str, str] | None = None

    async def channel_for(self, address: str) -> str:
        if self._channels is None or address.lower() not in self._channels:
            listed = await self._client.call("world_channel_list")
            self._channels = {
                str(channel.get("handle", "")).lower(): str(channel["id"])
                for channel in listed.get("channels", [])
                if channel.get("mode") == "direct"
                and str(channel.get("owner", "")).startswith("person:")
                and not any(w in str(channel.get("kind", "")).lower() for w in _NEVER_COLD)
            }
        channel = self._channels.get(address.lower())
        if channel is None:
            raise PortRejected("no_channel", "This person has no direct channel in this market.")
        return channel

    async def _channel_of(self, action: OutboxAction | None) -> str | None:
        """The channel of the person the action is for, by the market's own id."""
        if action is None or action.person_id is None:
            return None
        async with unit_of_work(self._sessions) as db:
            person = await db.get(Person, action.person_id)
        if person is None or not person.external_ref:
            return None
        listed = await self._client.call("world_channel_list")
        found = best_channel(list(listed.get("channels", [])), person.external_ref)
        return str(found["id"]) if found else None

    async def send(self, mail: OutboundMail, *, idempotency_key: str) -> Receipt:
        action = await self._action(idempotency_key)
        channel = await self._channel_of(action) or await self.channel_for(mail.to)
        claims = list((action.payload or {}).get("claims", [])) if action else []
        args: dict[str, Any] = {
            "channel_id": channel,
            "format": "text",
            "payload": {"subject": mail.subject, "body": mail.body, "text": mail.body},
            "idempotency_key": idempotency_key,
        }
        if action is not None and action.product_id:
            args["campaign_id"] = _campaign(action.product_id)
        if claims:
            # The evidence behind each claim the message makes, by the market's own ids.
            args["evidence_refs"] = [str(claim) for claim in claims][:32]
        receipt = _receipt(await self._client.call("world_channel_send", args), idempotency_key)
        await self._quote(action, idempotency_key)
        return receipt

    async def _quote(self, action: OutboxAction | None, key: str) -> None:
        """A message that offered a discount was approved before it left. The
        market's CRM keeps that as a quote carrying the owner's approval id."""
        pct = int((action.payload or {}).get("discount_pct") or 0) if action else 0
        if action is None or not pct or action.prospect_id is None or not action.product_id:
            return
        async with unit_of_work(self._sessions) as db:
            prospect = await db.get(Prospect, action.prospect_id)
            approval = await db.scalar(
                select(Approval).where(
                    Approval.action_id == action.id, Approval.status == ApprovalStatus.APPROVED
                )
            )
            # A market's product is in the owner's changes, not in the files.
            product = await effective.product_now(
                db, _NO_FILES, self._owner_id, action.product_id
            )
        pilot = product.offer.pilot if product is not None else None
        if prospect is None or approval is None or not approval.external_ref or pilot is None:
            return
        try:
            await self._client.call(
                "crm_create_quote",
                {
                    "lead_id": prospect.external_ref,
                    "product_id": action.product_id,
                    "price_cents": cents(money.discounted(pilot.price_usd, pct)),
                    "discount_pct": pct,
                    "approval_id": approval.external_ref,
                    "idempotency_key": f"{key}:quote"[:200],
                },
            )
        except PortError as error:
            log.warning("the quote could not be recorded: %s", error)


# The way forward. A state off this line (declined, opted out, with the owner)
# is always recorded.
_FORWARD = (
    PipelineState.NEW,
    PipelineState.RESEARCHED,
    PipelineState.CONTACTED,
    PipelineState.IN_CONVERSATION,
    PipelineState.CALL_BOOKED,
    PipelineState.PILOT_OFFERED,
    PipelineState.PILOT_ORDERED,
)


class SimHoursPipeline(_Port):
    async def record(self, update: PipelineUpdate, *, idempotency_key: str) -> Receipt:
        if update.opted_out_person_ref:
            # The market keeps its own list of who asked to be left alone.
            person = await self.record_opt_out(
                update.opted_out_person_ref,
                update.reason,
                idempotency_key=f"{idempotency_key}:person"[:200],
            )
            if update.state is not PipelineState.OPTED_OUT:
                return person  # a colleague may still be answered: the team stays open
        if update.inbound_person_ref:
            # The market keeps a record of a colleague who writes in on their own
            # at a team where someone else asked to be left alone.
            await self._client.call(
                "crm_record_inbound_contact",
                {
                    "lead_id": update.prospect_ref,
                    "person_id": update.inbound_person_ref,
                    "note": update.reason[:2000],
                    "idempotency_key": f"{idempotency_key}:inbound"[:200],
                },
            )
            try:
                answer = await self._client.call(
                    "crm_upsert_lead",
                    {
                        "lead_id": update.prospect_ref,
                        "stage": STAGE[update.state],
                        "reason": update.reason[:2000],
                        "idempotency_key": idempotency_key,
                    },
                )
            except PortRejected:
                # The market may keep the team's stage as it is. The contact is recorded.
                return Receipt(ref=idempotency_key)
            return _receipt(answer, idempotency_key)
        if update.state is PipelineState.PILOT_ORDERED:
            # The market sets this stage itself when the order is submitted, and
            # refuses it from anywhere else. Our own record already has it.
            return Receipt(ref=idempotency_key, repeat=True)
        if await self._behind(update):
            # Two records can leave in either order. The market's never goes back.
            return Receipt(ref=idempotency_key, repeat=True)
        stage = {
            "lead_id": update.prospect_ref,
            "stage": STAGE[update.state],
            "reason": update.reason[:2000],
            "idempotency_key": idempotency_key,
        }
        try:
            answer = await self._client.call("crm_upsert_lead", stage)
        except PortRejected as refused:
            if refused.code != "invalid_stage_transition":
                raise
            if "regress" in str(refused):
                # The market is already further along (an order moves the stage
                # itself). Nothing to record, and nothing went wrong.
                return Receipt(ref=idempotency_key, repeat=True)
            # This CRM wants a lead contacted or qualified before a call or a
            # proposal. They wrote in asking for it, which is what qualified means.
            try:
                await self._client.call(
                    "crm_upsert_lead",
                    {
                        "lead_id": update.prospect_ref,
                        "stage": "qualified",
                        "reason": "They wrote in and asked to go ahead.",
                        "idempotency_key": f"{idempotency_key}:qualified"[:200],
                    },
                )
                answer = await self._client.call(
                    "crm_upsert_lead",
                    {**stage, "idempotency_key": f"{idempotency_key}:again"[:200]},
                )
            except PortRejected as again:
                if again.code == "invalid_stage_transition" and "regress" in str(again):
                    return Receipt(ref=idempotency_key, repeat=True)
                raise
        return _receipt(answer, idempotency_key)

    async def _behind(self, update: PipelineUpdate) -> bool:
        """True when our own record of this team is already further along."""
        if update.state not in _FORWARD:
            return False
        async with unit_of_work(self._sessions) as db:
            states = await db.scalars(
                select(PipelineEntry.state)
                .join(Prospect, Prospect.id == PipelineEntry.prospect_id)
                .where(
                    Prospect.owner_id == self._owner_id,
                    Prospect.external_ref == update.prospect_ref,
                )
            )
            furthest = max((_FORWARD.index(s) for s in states if s in _FORWARD), default=-1)
        return furthest > _FORWARD.index(update.state)

    async def record_opt_out(self, person_ref: str, reason: str, *, idempotency_key: str) -> Receipt:
        answer = await self._client.call(
            "crm_record_opt_out",
            {"person_id": person_ref, "reason": reason[:2000], "idempotency_key": idempotency_key},
        )
        return _receipt(answer, idempotency_key)


class SimHoursCalendar(_Port):
    """The market's calendar offers named slots, not free times. The first open
    slot is taken; which one is in the receipt and the booking record."""

    async def _day(self) -> int | None:
        """The day of the run it is now, counted from 1. None with no run open."""
        async with unit_of_work(self._sessions) as db:
            run = await db.scalar(
                select(RunSession)
                .where(RunSession.owner_id == self._owner_id, RunSession.state == SessionState.OPEN)
                .order_by(RunSession.created_at.desc())
                .limit(1)
            )
        if run is None:
            return None
        return (run.virtual_now - run.virtual_started_at).days + 1

    async def book_call(self, request: CallRequest, *, idempotency_key: str) -> Receipt:
        slots = await self._client.call("calendar_list_slots", {"owner": "owner"})
        open_slots = soonest([str(slot) for slot in slots.get("slots", [])], await self._day())
        if not open_slots:
            raise PortRejected("slot_taken", "The owner's calendar has no open slot.")
        # The calendar books for a qualified lead; they asked for this call.
        await self._qualify(request.prospect_ref, "They asked for a call.", idempotency_key)
        answer = await self._client.call(
            "calendar_book_call",
            {
                "lead_id": request.prospect_ref,
                "slot": open_slots[0],
                "attendees": request.person_ref,
                "idempotency_key": idempotency_key,
            },
        )
        return Receipt(ref=_ref(answer, open_slots[0]), repeat=bool(answer.get("_replayed")))


class SimHoursApprovals(_Port):
    """A discount is asked for in the CRM, which answers from the owner's
    written decisions. Everything else goes to the owner's approval channel."""

    _channel: str | None = None
    _personas: dict[str, str] | None = None
    # True: a question to a person travels beside the work. False: in line.
    ask_beside: bool = False

    def __init__(self, client: WorldClient, sessions: Sessions, owner_id: str) -> None:
        super().__init__(client, sessions, owner_id)
        self._asked: set[str] = set()
        self._put_to: dict[str, int] = {}
        self._questions: set[asyncio.Task[None]] = set()

    async def _owner_channel(self) -> str:
        if self._channel is None:
            listed = await self._client.call("world_channel_list")
            chats = [
                c
                for c in listed.get("channels", [])
                if isinstance(c, dict)
                and ("slack" in str(c.get("kind", "")) or "approval" in str(c.get("handle", "")))
            ]
            # The channel named for approvals first, then any team chat.
            chats.sort(key=lambda c: (0 if "approval" in str(c.get("handle", "")) else 1))
            self._channel = (
                str(chats[0].get("handle") or chats[0]["id"]).lstrip("#") if chats else "approvals"
            )
        return self._channel

    async def request(self, request: ApprovalRequest, *, idempotency_key: str) -> Receipt:
        details = request.details or {}
        action = details.get("action") if isinstance(details.get("action"), dict) else {}
        waiting = await self._action(idempotency_key)
        lead, product = await self._subject(waiting)
        pct = _discount_named(action, details, request.summary)
        if request.kind == "discount" and pct and lead and product:
            try:
                answer = await self._client.call(
                    "crm_request_discount",
                    {
                        "lead_id": lead,
                        "product_id": product,
                        "discount_pct": pct,
                        "reason": request.summary[:2000],
                        "idempotency_key": idempotency_key,
                    },
                )
            except PortRejected as refused:
                # The CRM's "no written decision exists" is an answer, not a fault:
                # the discount is not approved, and the agent is told so.
                answer = {"reason": f"{refused.code}: no written owner decision allows {pct}%."}
            # Only an approved written decision returns an approval id. With none,
            # the discount is not allowed: the owner has not agreed to it.
            granted = answer.get("approval_id")
            ref = str(granted or f"no-discount-{idempotency_key}")[:200]
            await self._decided(
                ref,
                approved=bool(granted),
                note=(
                    f"A written owner decision allows {pct}% for this team."
                    if granted
                    else str(
                        answer.get("reason")
                        or answer.get("detail")
                        or f"No written owner decision allows {pct}% for this team."
                    )
                ),
            )
            return Receipt(ref=ref, repeat=bool(answer.get("_replayed")))
        if request.kind not in ("pilot-order", "discount"):
            return await self._ask(request, idempotency_key)
        order = action.get("order") if isinstance(action.get("order"), dict) else {}
        amount = cents(Decimal(str(order["price_usd"]))) if order.get("price_usd") else 0
        answer = await self._client.call(
            "teamchat_request_approval",
            {
                "channel": await self._owner_channel(),
                # An order is approved by its id, the one it is later placed under.
                "subject": (
                    _order_id(lead, product)
                    if request.kind == "pilot-order" and lead and product
                    else (lead or request.kind)
                )[:200],
                "amount": amount,
                "reason": request.summary[:2000],
                "idempotency_key": idempotency_key,
            },
        )
        return _receipt(answer, idempotency_key)

    async def _people(self) -> dict[str, str]:
        if self._personas is None:
            seen = await self._client.call("view")
            self._personas = {
                str(p.get("id")): str(p.get("display_name") or "")
                for p in seen.get("personas", [])
                if isinstance(p, dict) and p.get("id")
            }
        return self._personas

    async def _whom(self, question: str) -> str | None:
        """The owner's side has people: money questions go to finance, dates
        and capacity to operations, anything else to the owner."""
        people = await self._people()
        ours = {i: n for i, n in people.items() if "owner" in i.lower() or "owner" in n.lower()}
        if not ours:
            return None
        text = question.lower()

        def first(*words: str) -> str | None:
            return next((i for i in ours if any(w in i.lower() for w in words)), None)

        if re.search(r"discount|price|\$|budget|invoice|free", text) and first("finance"):
            return first("finance")
        if re.search(r"start|week|date|capacity|when|schedule", text) and first("ops"):
            return first("ops")
        plain = [i for i in ours if not re.search(r"ops|finance", i.lower())]
        return (plain or list(ours))[0]

    async def _ask(self, request: ApprovalRequest, idempotency_key: str) -> Receipt:
        """The approval channel decides exceptions only, so a plain question is
        put to the person. Their words come back as the decision's note, by
        the same road as any decision."""
        ref = f"asked-{idempotency_key}"[:200]
        if ref not in self._asked:
            self._asked.add(ref)
            if self.ask_beside:
                task = asyncio.create_task(self._ask_and_record(request, ref))
                self._questions.add(task)
                task.add_done_callback(self._questions.discard)
            else:
                await self._ask_and_record(request, ref)
        return Receipt(ref=ref)

    async def drain(self) -> None:
        """Wait for every question already asked."""
        while self._questions:
            await asyncio.gather(*list(self._questions), return_exceptions=True)

    async def _ask_and_record(self, request: ApprovalRequest, ref: str) -> None:
        """Asked beside the work: a person answers when the market's clock
        reaches them, which may be after the event in hand is answered. Their
        answer is then written as the decision it is."""
        whom = await self._whom(request.summary)
        said = ""
        if whom is not None and self._put_to.get(whom, 0) >= QUESTIONS_EACH:
            # Every question holds the whole market for most of a minute, and a
            # person asked again says what they said before.
            await self._decided(
                ref,
                approved=False,
                note=f"{whom} was not asked again: they have answered {QUESTIONS_EACH} "
                "questions this run. Decide from the owner's pages and rules on record; "
                "if only the owner can decide, hand the team to the owner.",
            )
            return
        if whom is not None:
            self._put_to[whom] = self._put_to.get(whom, 0) + 1
            try:
                answer = await self._client.patient().call(
                    "ask_person", {"persona_id": whom, "question": request.summary[:500]}
                )
            except PortError as error:
                log.warning("%s could not be asked: %s", whom, error)
                answer = {}
            said = next(
                (
                    str(answer[name])
                    for name in ("reply", "answer", "text", "response", "message", "content")
                    if isinstance(answer.get(name), str) and answer[name].strip()
                ),
                "",
            )
        note = f"{whom} answered: {said}" if said else "Nobody answered. Decide without it."
        await self._decided(ref, approved=bool(said), note=note)

    async def _subject(self, waiting: OutboxAction | None) -> tuple[str | None, str | None]:
        """The lead and product an approval request is about."""
        if waiting is None:
            return None, None
        async with unit_of_work(self._sessions) as db:
            subject = waiting
            target = (waiting.payload or {}).get("for_action")
            if target and target != str(waiting.id):
                subject = await db.get(OutboxAction, target) or waiting
            prospect = await db.get(Prospect, subject.prospect_id) if subject.prospect_id else None
            return (prospect.external_ref if prospect else None), subject.product_id

    async def post(self, text: str, *, idempotency_key: str) -> Receipt:
        """A note to the owner that needs no decision."""
        answer = await self._client.call(
            "teamchat_post",
            {
                "channel": await self._owner_channel(),
                "text": text[:2000],
                "idempotency_key": idempotency_key,
            },
        )
        return _receipt(answer, idempotency_key)


class SimHoursDelivery(_Port):
    """Pilot orders go to the market's delivery service with the order fields
    of Factory contract v1."""

    async def submit_order(self, order: PilotOrder, *, idempotency_key: str) -> Receipt:
        action = await self._action(idempotency_key)
        async with unit_of_work(self._sessions) as db:
            prospect = await db.scalar(
                select(Prospect).where(
                    Prospect.owner_id == self._owner_id,
                    Prospect.external_ref == order.prospect_ref,
                )
            )
            approval = (
                await db.scalar(
                    select(Approval).where(
                        Approval.owner_id == self._owner_id,
                        Approval.action_id == action.id,
                        Approval.status == ApprovalStatus.APPROVED,
                    )
                )
                if action is not None
                else None
            )
            client_name = prospect.name if prospect else order.prospect_ref
            approval_ref = approval.external_ref if approval else None
        order_id = _order_id(order.prospect_ref, order.product_id)
        args: dict[str, Any] = {
            "order_id": order_id[:200],
            "lead_id": order.prospect_ref,
            "product_id": order.product_id,
            "client_name": client_name[:200],
            "request_text": order.spec[:2000],
            "start_week": start_week(f"{order.title} {order.spec}"),
            "price_cents": cents(order.price_usd),
            "idempotency_key": idempotency_key,
        }
        if approval_ref:
            args["approval_id"] = approval_ref
        # An order is taken for a lead that is at least qualified: they asked for it.
        await self._qualify(order.prospect_ref, "They asked to order the pilot.", idempotency_key)
        answer = await self._client.call("crm_submit_delivery_order", args)
        return Receipt(ref=order_id[:200], repeat=bool(answer.get("_replayed")))

    async def order_status(self, order_ref: str) -> OrderState:
        answer = await self._client.call("crm_get_delivery_order", {"order_id": order_ref})
        order = answer.get("order") if isinstance(answer.get("order"), dict) else answer
        state = str(order.get("state") or order.get("status") or "placed").lower()
        return OrderState(
            order_ref=order_ref,
            status=_ORDER_STATUS.get(state, OrderStatus.PLACED),
            detail=str(order.get("note") or order.get("stage") or state)[:2000],
        )


async def person_ref_of(sessions: Sessions, owner_id: str, address: str) -> str | None:
    async with unit_of_work(sessions) as db:
        return await db.scalar(
            select(Person.external_ref).where(Person.owner_id == owner_id, Person.address == address)
        )

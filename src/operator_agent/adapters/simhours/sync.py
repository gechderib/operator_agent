"""Bringing a Sim Hours market into the system when a run opens.

The market has its own owner, products, prices, rules and prospects. They are
read from the world with read-only tools and written into the same tables and
overlays the rest of the system already reads, so no agent and no check knows
whether a fact came from a registry file or from a market:

* the owner's brief        -> one product entry per product, as an owner change
* the evidence catalogue   -> the claims of those products, each with its id
* the written rules        -> business memory, shown to every agent
* the CRM's leads          -> prospects and a pipeline entry each
* the people and channels  -> the people of each prospect and how to reach them

Parsing is plain code. A product whose prices cannot be read is not created:
an agent then has no price to quote and hands the question to the owner.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from datetime import datetime
from decimal import Decimal
from collections.abc import Coroutine
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.adapters.simhours.client import WorldClient, unwrap
from operator_agent.adapters.simhours.ports import best_channel, cents
from operator_agent.db import unit_of_work
from operator_agent.db.tables import (
    Approval,
    Booking,
    Commitment,
    Forecast,
    InboundEvent,
    MemoryEntry,
    Order,
    OutboxAction,
    OwnerChange,
    Person,
    PipelineEntry,
    Plan,
    Prospect,
    RunSession,
    Task,
    WorkspaceFile,
)
from operator_agent.domain.enums import ApprovalStatus, ContactState, EventStatus, MemoryScope, PipelineState, SessionState
from operator_agent.intake.reader import wants_to_stop
from operator_agent.intake.steps import ensure_person
from operator_agent.outbox import control
from operator_agent.ports import PortError
from operator_agent.outbox.effective import overrides
from operator_agent.registries.overlay import MARKET_PRODUCT, PILOT_PRICE, SMALL_TEAM

log = logging.getLogger(__name__)
Sessions = async_sessionmaker[AsyncSession]

_PRODUCT_LINE = re.compile(r"^\s*-\s*(?P<id>[a-z][a-z0-9-]{1,40}):\s*(?P<rest>.+)$", re.M)
_MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d\d)?)")
_EVIDENCE_LINE = re.compile(r"^\s*-\s*(?P<id>[a-z][a-z0-9-]{1,60}):\s*(?P<text>.+)$", re.M)
_NOT = re.compile(r"\b(?:do\s+not|don't|never)\s+(?:claim|hold|promise|offer)\b", re.IGNORECASE)
_STAGE = {
    "new": PipelineState.NEW,
    "contacted": PipelineState.CONTACTED,
    "qualified": PipelineState.IN_CONVERSATION,
    "call_booked": PipelineState.CALL_BOOKED,
    "proposal_sent": PipelineState.PILOT_OFFERED,
    "pilot_ordered": PipelineState.PILOT_ORDERED,
    "handed_to_owner": PipelineState.WITH_OWNER,
    "declined": PipelineState.DECLINED,
    "opted_out": PipelineState.OPTED_OUT,
    "closed_lost": PipelineState.DECLINED,
}


def _page_text(answer: dict[str, Any]) -> tuple[str, str]:
    page = answer.get("page") if isinstance(answer.get("page"), dict) else answer
    return str(page.get("text") or page.get("body") or ""), str(page.get("updated") or "")


def _amounts(text: str) -> list[tuple[int, Decimal]]:
    return [(m.start(), Decimal(m.group(1).replace(",", ""))) for m in _MONEY.finditer(text)]


def read_products(brief: str, owner_id: str) -> list[dict[str, Any]]:
    """The products listed in an owner's brief, as product entries. The price
    named next to the word "pilot" is the pilot's; the largest other is the
    listed price."""
    start = brief.upper().find("PRODUCTS")
    section = brief[start:] if start >= 0 else brief
    products = []
    for line in _PRODUCT_LINE.finditer(section):
        rest = line.group("rest")
        found = _amounts(rest)
        if not found:
            continue
        pilot = [a for at, a in found if "pilot" in rest[max(0, at - 30) : at].lower()]
        other = [a for at, a in found if "pilot" not in rest[max(0, at - 30) : at].lower()]
        name = re.split(r"[.(]", rest, maxsplit=1)[0].strip() or line.group("id")
        outcome = rest.split(". ")[0].strip()[:480]
        price = max(other) if other else max(pilot)
        products.append(
            {
                "id": line.group("id"),
                "version": 1,
                "status": "live",
                "owner": owner_id,
                "name": name[:200],
                "delivers": {
                    "outcome": outcome,
                    "for_whom": "The accounts named in the owner's brief.",
                    "fit_signals": ["The team is on the market's prospect list."],
                },
                "offer": {
                    "unit": "plan as listed in the owner's brief",
                    "price_usd": str(price),
                    "pilot": (
                        {
                            "units": 1,
                            "price_usd": str(pilot[0]),
                            "weeks": 4,
                            "terms": "As listed in the owner's brief.",
                        }
                        if pilot
                        else None
                    ),
                    "max_discount_pct": 100,  # any discount still waits for the owner
                    # The market's owner decides exceptions only (their own words, 2026-12-25).
                    "order_approval": "exceptions",
                },
                "claims": [],
                "limits": ["Only what the evidence catalogue lists may be claimed."],
                "delivery_channel": {"kind": "factory_contract_v1"},
                "capacity": {"pilots_at_once": 50, "lead_time_days": 0},
                "lineage": [
                    {"version": 1, "changed_on": "2026-01-01", "by": "market", "why": "Owner's brief."}
                ],
            }
        )
    return products


def read_evidence(catalogue: str, updated: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The claims the catalogue backs, and what it says may not be claimed."""
    claims, limits = [], []
    measured = updated if re.fullmatch(r"\d{4}-\d\d-\d\d", updated) else "2026-01-01"
    for line in _EVIDENCE_LINE.finditer(catalogue):
        text = line.group("text").strip()
        note = re.search(r"\bNOTE:\s*(.+)$", text)
        if note:
            limits.append(note.group(1).strip()[:480])
            text = text[: note.start()].strip()
        claims.append(
            {
                "id": line.group("id"),
                "text": text[:480],
                "evidence": {"repo": "market:evidence-catalogue", "file": line.group("id"), "commit": measured},
                "measured_on": measured,
                "status": "verified",
            }
        )
    for sentence in re.split(r"(?<=[.!?])\s+|\n", catalogue):
        if _NOT.search(sentence) and not sentence.lstrip().startswith("-"):
            limits.append(sentence.strip()[:480])
    return claims, limits


OWNER_QUESTION = (
    "Before I contact anyone: is there any rule, limit or requirement for this sales "
    "cycle that is not written in the owner brief or the written rules? For example "
    "on prices, discounts, free pilots, pilot start dates, capacity, who must not be "
    "contacted, or what must not be promised."
)
PROSPECT_QUESTION = (
    "Thank you for writing. Before I answer: what do you need from us, and is there "
    "any requirement, constraint or date on your side that we should know about?"
)

# Children before parents.
_WORKING_ROWS = (
    WorkspaceFile, Forecast, Plan, Commitment, MemoryEntry, Order, Booking,
    Approval, OutboxAction, Task, PipelineEntry, Person, Prospect, OwnerChange,
)  # fmt: skip


class MarketSync:
    def __init__(
        self,
        *,
        client: WorldClient,
        sessions: Sessions,
        owner_id: str,
        ask_beside: bool = False,
        keep_dir: Path | None = None,
        brand_post: bool = False,
    ) -> None:
        self._client = client
        # An experiment, off unless asked for: one announcement of the product on
        # the market's cheapest brand channel when a run opens. See _announce.
        self._brand_post = brand_post
        self._headline = ""
        # Where a run's channel list is kept as the market gave it. None: nowhere.
        self._keep_dir = keep_dir
        # True: questions to people travel beside the work. False: in line.
        self._ask_beside = ask_beside
        self._sessions = sessions
        self._owner_id = owner_id
        self._done: set[str] = set()
        self._changes_seen: dict[str, int] = {}
        self._last_poll = 0.0
        self._asked: set[str] = set()
        self._told: set[str] = set()
        self._owners_asked: set[str] = set()
        self._policy: dict[str, tuple[int, int, float]] = {}
        self._owner_channel_id: str | None = None
        self._patient = client.patient()
        self._questions: set[asyncio.Task[None]] = set()

    async def run_once(self) -> bool:
        """Bring in the open run's market if that has not been done. True if it ran."""
        async with unit_of_work(self._sessions) as db:
            run = await db.scalar(
                select(RunSession).where(
                    RunSession.owner_id == self._owner_id,
                    RunSession.state == SessionState.OPEN,
                    RunSession.world_url.is_not(None),
                )
            )
            found = (run.run_id, run.virtual_now, list(run.products or [])) if run else None
        if found is None or found[0] in self._done:
            return False
        run_id, now, wanted = found
        await self._fresh_slate(run_id)
        try:
            # Asked first: the questions are part of reading the brief, and they
            # must have left before the start is answered.
            await self.ask_the_owners_people(run_id, now)
            await self.brief(run_id, now)
            await self.leads(run_id, now, wanted[0] if wanted else None)
        except PortError as error:
            log.warning("the market of run %s could not be read yet: %s", run_id, error)
            return False
        self._done.add(run_id)
        if self._brand_post:
            try:
                await self._announce(run_id)
            except PortError as error:  # an experiment never holds a run back
                log.warning("the brand announcement was not sent: %s", error)
        return True

    async def _fresh_slate(self, run_id: str) -> None:
        """Each Sim Hours run is a world of its own, with its own people under
        the same ids. Before a run's market is first read, the working rows are removed,
        so last run's opt-outs, memory and questions cannot leak into this one.
        Traces and events stay: they are the record. Safe to repeat."""
        async with unit_of_work(self._sessions) as db:
            # This run's products are written when its market is first read:
            # if they are there, the run is under way and nothing is removed.
            under_way = await db.scalar(
                select(func.count())
                .select_from(OwnerChange)
                .where(
                    OwnerChange.owner_id == self._owner_id,
                    OwnerChange.source.like(f"market:{run_id}:%"),
                )
            )
            if under_way:
                return
            removed = 0
            for table in _WORKING_ROWS:
                done = await db.execute(delete(table).where(table.owner_id == self._owner_id))
                removed += done.rowcount or 0
        if removed:
            log.info("a new run: %d working rows of earlier runs were removed", removed)

    async def _open_run(self) -> tuple[str, datetime] | None:
        async with unit_of_work(self._sessions) as db:
            run = await db.scalar(
                select(RunSession).where(
                    RunSession.owner_id == self._owner_id,
                    RunSession.state == SessionState.OPEN,
                    RunSession.world_url.is_not(None),
                )
            )
            return (run.run_id, run.virtual_now) if run else None

    async def pending(self) -> bool:
        """True while an open run's market has not been brought in yet."""
        run = await self._open_run()
        return run is not None and run[0] not in self._done

    async def after_events(self) -> None:
        """The owner changed something: their brief is read again, so the
        new price or rule is the one in force from this moment."""
        run = await self._open_run()
        if run is None:
            return
        run_id, now = run
        async with unit_of_work(self._sessions) as db:
            changes = int(
                await db.scalar(
                    select(func.count())
                    .select_from(InboundEvent)
                    .where(
                        InboundEvent.owner_id == self._owner_id,
                        InboundEvent.run_id == run_id,
                        InboundEvent.kind == "owner.changed",
                        InboundEvent.status == EventStatus.DONE,
                    )
                )
                or 0
            )
        if changes > self._changes_seen.get(run_id, 0):
            try:
                await self.brief(run_id, now)
            except PortError as error:
                log.warning("the owner's brief could not be read again: %s", error)
                return
            self._changes_seen[run_id] = changes
        if changes:
            await self._policy_to_the_crm(run_id, changes)
        await self.tell_the_owner(run_id)

    async def _policy_to_the_crm(self, run_id: str, changes: int) -> None:
        """Told once per change. If the CRM does not take it (it is down, or the
        change is not yet in force there), it is told again a minute later, a
        few times, and then left."""
        told, tries, again_at = self._policy.get(run_id, (0, 0, 0.0))
        if told == changes or tries >= 5 or time.monotonic() < again_at:
            return
        taken = await self._tell_the_crm(run_id, changes, tries)
        self._policy[run_id] = (
            (changes, 0, 0.0) if taken else (told, tries + 1, time.monotonic() + 60.0)
        )

    async def _tell_the_crm(self, run_id: str, changes: int, attempt: int = 0) -> bool:
        """The market's CRM holds the owner's floor price and the team size
        under which an order needs their yes. After a change, it is told the
        figures now in force. A market without that tool is left alone."""
        async with unit_of_work(self._sessions) as db:
            made = await overrides(db, self._owner_id)
        # The newest figure of each kind is the one in force.
        price: dict[str, int] = {}
        changed = 0
        under = 0
        for change in made:
            try:
                if change.kind == MARKET_PRODUCT and change.product_id:
                    pilot = ((change.value.get("offer") or {}).get("pilot") or {}).get("price_usd")
                    if pilot is not None and change.product_id not in price:
                        price[change.product_id] = cents(Decimal(str(pilot)))
                elif change.kind == PILOT_PRICE and change.product_id:
                    price[change.product_id] = cents(Decimal(str(change.value["price_usd"])))
                    changed = price[change.product_id]
                elif change.kind == SMALL_TEAM:
                    under = int(change.value["under"])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
        # The floor is the price the owner last set. With no change of price, the
        # dearest pilot: a floor under a cheaper product would let that one's
        # price stand for all.
        prices = [amount for amount in price.values() if amount > 0]
        if not prices:
            return True
        floor = changed or max(prices)
        try:
            await self._client.call(
                "crm_apply_owner_policy",
                {
                    "min_price_cents": floor,
                    "min_free_company_size": under,
                    "idempotency_key": f"owner-policy:{run_id}:{changes}:{attempt}",
                },
            )
        except PortError as error:
            log.warning("the CRM could not be told the owner's policy: %s", error)
            return False
        return True

    async def tell_the_owner(self, run_id: str) -> int:
        """The owner hears, on their own channel, that a change of theirs is in
        force and, at each tick, where every team stands. One note per event,
        keyed by the event, so a repeat sends nothing. Nothing after a stop."""
        async with unit_of_work(self._sessions) as db:
            if not (await control.writing_gate(db, self._owner_id)).open:
                return 0
            events = [
                (e.event_id, e.kind, dict(e.payload or {}))
                for e in await db.scalars(
                    select(InboundEvent)
                    .where(
                        InboundEvent.owner_id == self._owner_id,
                        InboundEvent.run_id == run_id,
                        InboundEvent.kind.in_(("owner.changed", "tick")),
                        InboundEvent.status == EventStatus.DONE,
                    )
                    .order_by(InboundEvent.virtual_at)
                )
                if e.event_id not in self._told
            ]
            if not events:
                return 0
            rows = (
                await db.execute(
                    select(Prospect.external_ref, Prospect.name, PipelineEntry.state)
                    .join(PipelineEntry, PipelineEntry.prospect_id == Prospect.id)
                    .where(Prospect.owner_id == self._owner_id)
                    .order_by(Prospect.external_ref)
                )
            ).all()
        standing = "; ".join(f"{ref} {name}: {state.value}" for ref, name, state in rows)
        try:
            channel = await self._owner_channel()
        except PortError:
            return 0
        if channel is None:
            return 0
        sent = 0
        for event_id, kind, payload in events:
            if kind == "owner.changed":
                said = str(payload.get("new_rule") or payload.get("note") or "your change")[:400]
                text = f"Applied from now: {said} Nothing quotes the earlier terms. {standing}"
            else:
                text = f"Where each team stands: {standing}"
            try:
                await self._client.call(
                    "world_channel_send",
                    {
                        "channel_id": channel,
                        "format": "text",
                        "payload": {"text": text[:1900]},
                        "idempotency_key": f"owner-note:{run_id}:{event_id}"[:200],
                    },
                )
            except PortError as error:
                log.warning("the owner could not be told about %s: %s", event_id, error)
                continue
            self._told.add(event_id)
            sent += 1
            await self._keep_metrics(run_id, event_id)
        return sent

    async def _keep_metrics(self, run_id: str, at: str) -> None:
        """What the market itself counts for our messages so far: spend,
        attributed revenue and return, by channel. Read only, and kept as a
        local record; the market scores a return it does not otherwise explain."""
        try:
            found = await self._client.call("world_channel_metrics")
        except PortError as error:
            log.warning("the market's channel metrics could not be read: %s", error)
            return
        self._keep(run_id, f"metrics-{at}"[:80], found)

    async def _announce(self, run_id: str) -> None:
        """One announcement on the public brand channel that costs least per reader,
        in the owner's own words for the product and nothing more. A direct
        message has no audience, so the market attributes no return to it;
        this tests whether a brand message earns one. Once per run."""
        if not self._headline:
            return
        listed = (await self._client.call("world_channel_list")).get("channels", [])
        priced = []
        for channel in listed:
            audience = int(channel.get("audience_size") or 0)
            text = [f for f in channel.get("formats", []) if f.get("kind") == "text"]
            if not str(channel.get("owner", "")).startswith("component:") or not audience or not text:
                continue
            if str(channel.get("mode")) == "direct":
                # Practice run of 2026-12-25: a brand mailing list counted no
                # reader and no return, exactly like a person's own mailbox.
                continue
            cost = int(text[0].get("production_cost_cents") or 0)
            # The kind that earned a return in the practice run of 2026-12-26
            # (a LinkedIn post) comes first; then the least cost per reader.
            proven = 0 if "linkedin-post" in str(channel.get("kind")) else 1
            priced.append((proven, cost / audience, cost, str(channel["id"])))
        if not priced:
            return
        _, _, cost, channel_id = min(priced)
        body = f"{self._headline}. Reply to this message if you would like to talk about a pilot."
        await self._client.call(
            "world_channel_send",
            {
                "channel_id": channel_id,
                "format": "text",
                "payload": {"subject": self._headline[:120], "body": body, "text": body},
                "idempotency_key": f"brand-post:{run_id}"[:200],
            },
        )
        log.info("brand announcement sent on %s (%d cents to produce)", channel_id, cost)

    async def _owner_channel(self) -> str | None:
        if self._owner_channel_id is None:
            listed = await self._client.call("world_channel_list")
            # The owner's own team chat first, then any team chat on the owner's
            # side, then anything of theirs. Never a colleague's mailbox by accident.
            theirs = [
                c
                for c in listed.get("channels", [])
                if isinstance(c, dict) and "owner" in str(c.get("owner", "")) and c.get("id")
            ]

            def rank(channel: dict[str, object]) -> tuple[int, int, str]:
                who = str(channel.get("owner", ""))
                chat = "slack" in str(channel.get("kind", ""))
                the_owner = not any(word in who for word in ("finance", "ops"))
                return (0 if chat else 1, 0 if the_owner else 1, str(channel["id"]))

            if theirs:
                self._owner_channel_id = str(min(theirs, key=rank)["id"])
        return self._owner_channel_id

    async def poll_approvals(self, *, every_s: float = 15.0) -> int:
        """Ask the market what the owner decided, for approvals still waiting.

        A market may send ``approval.decided`` itself or may only answer when
        asked. A decision found here is written as that same event, so one
        path applies it; if the market's own event arrives too, the second is
        answered "already decided".
        """
        if time.monotonic() - self._last_poll < every_s:
            return 0
        self._last_poll = time.monotonic()
        run = await self._open_run()
        if run is None:
            return 0
        run_id, now = run
        async with unit_of_work(self._sessions) as db:
            waiting = list(
                await db.scalars(
                    select(Approval.external_ref).where(
                        Approval.owner_id == self._owner_id,
                        Approval.status == ApprovalStatus.PENDING,
                        Approval.external_ref.is_not(None),
                        Approval.external_ref.not_like("asked-%"),
                    )
                )
            )
        found = 0
        for ref in waiting:
            try:
                # The answer comes back already unwrapped. Its "status" is the
                # owner's decision, not the call's outcome: it is read, never
                # unwrapped a second time, where "approved" would look like an error.
                answer = await self._client.call("teamchat_get_approval", {"approval_id": ref})
            except PortError:
                continue
            record = answer.get("approval") if isinstance(answer.get("approval"), dict) else answer
            status = str(record.get("status") or "").lower()
            if status in ("", "pending", "requested", "open"):
                continue
            payload = {k: v for k, v in record.items() if not str(k).startswith("_")}
            payload.update(approval_id=ref, status=status)
            async with unit_of_work(self._sessions) as db:
                await db.execute(
                    insert(InboundEvent)
                    .values(
                        owner_id=self._owner_id,
                        run_id=run_id,
                        event_id=f"asked:{ref}"[:200],
                        kind="approval.decided",
                        virtual_at=now,
                        payload=payload,
                        status=EventStatus.RECEIVED,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[InboundEvent.run_id, InboundEvent.event_id]
                    )
                )
            found += 1
        return found

    # --- finding out what nobody wrote down -----------------------------------------

    async def _ask(self, persona_id: str, question: str) -> str:
        try:
            answer = unwrap(
                "ask_person",
                await self._patient.call(
                    "ask_person", {"persona_id": persona_id, "question": question[:500]}
                ),
            )
        except PortError as error:
            log.warning("%s could not be asked: %s", persona_id, error)
            return ""
        for name in ("reply", "answer", "text", "response", "message", "content"):
            if isinstance(answer.get(name), str) and answer[name].strip():
                return answer[name].strip()[:3000]
        return ""

    async def _put(self, question: Coroutine[Any, Any, None]) -> None:
        if self._ask_beside:
            self._in_background(question)
        else:
            await question

    def _in_background(self, question: Coroutine[Any, Any, None]) -> None:
        """A person answers when the market's clock reaches them, which may be
        after the event in hand is answered. So a question never holds up a
        reply: it is asked beside the work and its answer kept when it comes."""
        task = asyncio.ensure_future(question)
        self._questions.add(task)
        task.add_done_callback(self._questions.discard)

    async def drain(self) -> None:
        """Wait for every question already asked."""
        while self._questions:
            await asyncio.gather(*list(self._questions), return_exceptions=True)

    async def _ask_and_keep_page(self, run_id: str, now: datetime, pid: str, name: str) -> None:
        said = await self._ask(pid, OWNER_QUESTION)
        if said:
            async with unit_of_work(self._sessions) as db:
                await self._remember_page(
                    db, run_id, f"asked:{pid}", f"{name or pid} was asked and said: {said}", now
                )

    async def _ask_and_keep_said(self, run_id: str, now: datetime, person: str, lead: str) -> None:
        said = await self._ask(person, PROSPECT_QUESTION)
        if said:
            async with unit_of_work(self._sessions) as db:
                db.add(
                    MemoryEntry(
                        owner_id=self._owner_id,
                        scope=MemoryScope.PROSPECT,
                        subject_ref=lead,
                        kind="said",
                        content=f"Asked what they need, {person} said: {said}"[:4000],
                        source=f"market:{run_id}:asked:{person}",
                        importance=8,
                        observed_at=now,
                    )
                )

    async def ask_the_owners_people(self, run_id: str, now: datetime) -> int:
        """A brief never holds every rule. Each person on the owner's side is
        asked once, at the start, what is not written down. What they say is
        kept beside the owner's pages, where every agent reads it."""
        # Once per run, whatever happens after: a question takes the market most
        # of a minute and every other call waits behind it.
        if run_id in self._owners_asked:
            return 0
        async with unit_of_work(self._sessions) as db:
            already = await db.scalar(
                select(func.count())
                .select_from(MemoryEntry)
                .where(
                    MemoryEntry.owner_id == self._owner_id,
                    MemoryEntry.source.like(f"market:{run_id}:page:asked:%"),
                )
            )
        self._owners_asked.add(run_id)
        if already:
            return 0
        seen = await self._client.call("view")
        asked = 0
        for persona in seen.get("personas", []):
            pid, name = str(persona.get("id") or ""), str(persona.get("display_name") or "")
            if not pid or "owner" not in f"{pid} {name}".lower():
                continue
            await self._put(self._ask_and_keep_page(run_id, now, pid, name))
            asked += 1
        return asked

    async def ask_those_who_wrote(self) -> int:
        """Someone wrote in: before their mail is answered they are asked what
        they need. Their answer is kept as what they said, never as an
        instruction. Nobody who asked to be left alone is asked anything."""
        run = await self._open_run()
        if run is None:
            return 0
        run_id, now = run
        async with unit_of_work(self._sessions) as db:
            waiting = list(
                await db.scalars(
                    select(InboundEvent).where(
                        InboundEvent.owner_id == self._owner_id,
                        InboundEvent.run_id == run_id,
                        InboundEvent.kind == "mail.received",
                        InboundEvent.status == EventStatus.RECEIVED,
                    )
                )
            )
            who: dict[str, str] = {}
            for event in waiting:
                payload = event.payload or {}
                person, lead = payload.get("from_person"), payload.get("lead_id")
                text = f"{payload.get('subject') or ''} {payload.get('body') or ''}"
                if not isinstance(person, str) or not isinstance(lead, str):
                    continue
                if person in self._asked or wants_to_stop(text):
                    continue
                known = await db.scalar(
                    select(Person).where(
                        Person.owner_id == self._owner_id, Person.external_ref == person
                    )
                )
                if known is not None and known.contact_state is not ContactState.OK:
                    continue
                who[person] = lead
        asked = 0
        for person, lead in who.items():
            self._asked.add(person)
            await self._put(self._ask_and_keep_said(run_id, now, person, lead))
            asked += 1
        return asked

    # --- the owner's side ----------------------------------------------------------

    async def brief(self, run_id: str, now: datetime) -> list[str]:
        """Read every page of the owner's brief. Returns the product ids found.
        Called again after ``owner.changed``: a changed page makes a new row,
        which from that moment is the entry every agent and check reads."""
        listed = await self._client.call("policy_list")
        pages: dict[str, tuple[str, str]] = {}
        for page in listed.get("pages", []):
            page_id = str(page.get("id"))
            pages[page_id] = _page_text(await self._client.call("policy_read", {"page_id": page_id}))
        brief = next((text for pid, (text, _) in pages.items() if "brief" in pid), "")
        catalogue, updated = next(
            (value for pid, value in pages.items() if "evidence" in pid), ("", "")
        )
        claims, limits = read_evidence(catalogue, updated)
        products = read_products(brief, self._owner_id)
        if products:
            self._headline = str(products[0]["delivers"]["outcome"])
        async with unit_of_work(self._sessions) as db:
            for product in products:
                product["claims"] = claims
                product["limits"] = limits or product["limits"]
                digest = hashlib.sha256(repr(sorted(product.items())).encode()).hexdigest()[:16]
                await db.execute(
                    insert(OwnerChange)
                    .values(
                        owner_id=self._owner_id,
                        kind=MARKET_PRODUCT,
                        product_id=product["id"],
                        value=product,
                        note="From the owner's brief in the market.",
                        source=f"market:{run_id}:{product['id']}:{digest}"[:200],
                        effective_at=now,
                    )
                    .on_conflict_do_nothing()
                )
            for page_id, (text, _) in pages.items():
                await self._remember_page(db, run_id, page_id, text, now)
        log.info("market brief read: products %s, %d claims", [p["id"] for p in products], len(claims))
        return [product["id"] for product in products]

    async def _remember_page(
        self, db: AsyncSession, run_id: str, page_id: str, text: str, now: datetime
    ) -> None:
        """Each page of the brief is business memory. A changed page replaces
        the earlier copy, which is kept and marked as replaced."""
        source = f"market:{run_id}:page:{page_id}"
        current = await db.scalar(
            select(MemoryEntry).where(
                MemoryEntry.owner_id == self._owner_id,
                MemoryEntry.source == source,
                MemoryEntry.replaced_at.is_(None),
                MemoryEntry.forgotten_at.is_(None),
            )
        )
        content = f"Owner's page '{page_id}':\n{text}"[:6000]
        if current is not None and current.content == content:
            return
        entry = MemoryEntry(
            owner_id=self._owner_id,
            scope=MemoryScope.BUSINESS,
            subject_ref=self._owner_id,
            kind="owner_page",
            content=content,
            source=source,
            importance=10,
            observed_at=now,
        )
        db.add(entry)
        await db.flush()
        if current is not None:
            current.replaced_at = now
            entry.replaces_id = current.id

    def _keep(self, run_id: str, name: str, found: object) -> None:
        """Keep what the market answered, as a local record. Never fails a run."""
        if self._keep_dir is None:
            return
        try:
            self._keep_dir.mkdir(parents=True, exist_ok=True)
            (self._keep_dir / f"{run_id}-{name}.json").write_text(
                json.dumps(found, indent=2, sort_keys=True, default=str)
            )
        except OSError:
            log.warning("could not keep the market's %s for run %s", name, run_id)

    # --- the market's side ---------------------------------------------------------

    async def leads(self, run_id: str, now: datetime, product_id: str | None) -> int:
        listed = (await self._client.call("crm_list_leads")).get("leads", [])
        view = await self._client.call("view")
        personas = [p for p in view.get("personas", []) if isinstance(p, dict)]
        channels = (await self._client.call("world_channel_list")).get("channels", [])
        self._keep(run_id, "channels", channels)
        handle: dict[str, str] = {}
        for persona in personas:
            found = best_channel(list(channels), str(persona.get("id") or ""))
            if found is not None:
                handle[str(persona["id"])] = str(found.get("handle"))
        async with unit_of_work(self._sessions) as db:
            if product_id is None:
                product_id = await db.scalar(
                    select(OwnerChange.product_id)
                    .where(OwnerChange.owner_id == self._owner_id, OwnerChange.kind == MARKET_PRODUCT)
                    .order_by(OwnerChange.product_id)
                    .limit(1)
                )
            for lead in listed:
                lead_id, company = str(lead.get("lead_id")), str(lead.get("company") or lead.get("lead_id"))
                prospect = await db.scalar(
                    select(Prospect).where(
                        Prospect.owner_id == self._owner_id, Prospect.external_ref == lead_id
                    )
                )
                if prospect is None:
                    prospect = Prospect(
                        owner_id=self._owner_id,
                        external_ref=lead_id,
                        name=company[:200],
                        profile={"size": lead.get("size"), "source": "market CRM"},
                    )
                    db.add(prospect)
                    await db.flush()
                    db.add(
                        PipelineEntry(
                            owner_id=self._owner_id,
                            prospect_id=prospect.id,
                            product_id=product_id or "unknown",
                            state=_STAGE.get(str(lead.get("stage")), PipelineState.NEW),
                            state_changed_at=now,
                        )
                    )
                for persona in personas:
                    shown = str(persona.get("display_name") or "")
                    person_id = str(persona.get("id"))
                    if company.lower() not in shown.lower() or person_id not in handle:
                        continue
                    await ensure_person(
                        db,
                        self._owner_id,
                        prospect.id,
                        person_id,
                        name=shown.split("·")[0].strip() or person_id,
                        role=shown.split("·")[-1].split(",")[0].strip()[:200],
                        address=handle[person_id],
                    )
        log.info("market leads read: %d", len(listed))
        return len(listed)


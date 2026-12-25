"""The tools an agent can be given.

A tool is plain code. An agent can ask for one by name with arguments; the
executor checks that the agent's registry entry grants it, checks the
arguments against the tool's shape, and runs it. Three things hold for every
tool here:

* Who and what a tool acts on comes from the task, not from the agent. An
  agent answering Dana cannot address a message to anyone outside Dana's team.
* No tool reaches the world. The ``propose_*`` tools write a draft to the
  outbox, where the policy check and the dispatcher take over.
* A tool run twice with the same task and turn does its work once, so a
  restart in the middle of a step repeats nothing.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from operator_agent.agents import context
from operator_agent.agents.env import Env
from operator_agent.db.tables import (
    Approval,
    Booking,
    Forecast,
    MemoryEntry,
    OutboxAction,
    Person,
    PipelineEntry,
    Plan,
    Prospect,
    Task,
    WorkspaceFile,
)
from operator_agent.domain.enums import (
    ActionType,
    ApprovalStatus,
    BookingStatus,
    ContactState,
    MemoryScope,
    OutboxStatus,
    PipelineState,
    PlanScope,
    PlanStatus,
    TaskStatus,
    ToolName,
)
from operator_agent.domain.shapes import (
    ApprovalRequest,
    CallRequest,
    OutboundMail,
    PilotOrder,
    PipelineUpdate,
)
from operator_agent.outbox import (
    ApprovalDraft,
    CallDraft,
    MailDraft,
    OrderDraft,
    PipelineDraft,
    money,
    propose,
)
from operator_agent.outbox.drafts import Draft
from operator_agent.outbox.review import review_one

MAX_DRAFTS_PER_TASK = 2
_CLOSED = (PipelineState.DECLINED, PipelineState.OPTED_OUT)
_PATH = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,198}[a-z0-9]$")

# A second reading of a draft, by a model, before it is proposed. Returns the
# problems it found. Set by the executor when the reviewer is turned on.
Review = Callable[[Env, str, str, tuple[str, ...]], Awaitable[list[str]]]


class ToolError(Exception):
    """The tool could not do what was asked. The message goes back to the agent."""


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


@dataclass(frozen=True)
class Tool:
    name: ToolName
    description: str
    args: type[Args]
    run: Callable[[Env, Any], Awaitable[dict[str, Any]]]

    def signature(self) -> str:
        fields = []
        for name, field in self.args.model_fields.items():
            fields.append(
                f"{name}{'' if field.is_required() else '?'}: "
                f"{_shape(field.annotation)}{_limit(field)}"
            )
        return f"{self.name.value}({', '.join(fields)}) - {self.description}"


def _shape(kind: Any) -> str:
    """A type as a model can read it: the values a field accepts, and the
    fields of anything nested, not just the word "list" or "Literal"."""
    origin, inner = get_origin(kind), get_args(kind)
    if origin is Literal:
        return " | ".join(f'"{value}"' for value in inner)
    if origin in (UnionType, Union):
        return _shape(next(part for part in inner if part is not type(None)))
    if origin is list:
        return f"[{_shape(inner[0]) if inner else 'any'}, ...]"
    if origin is dict or kind is dict:
        return "object"
    if isinstance(kind, type) and issubclass(kind, Enum):
        return " | ".join(f'"{member.value}"' for member in kind)
    if isinstance(kind, type) and issubclass(kind, BaseModel):
        parts = [
            f"{name}{'' if field.is_required() else '?'}: {_shape(field.annotation)}"
            for name, field in kind.model_fields.items()
        ]
        return "{" + ", ".join(parts) + "}"
    if kind is datetime:
        return "time with zone, e.g. 2027-01-12T15:00:00+00:00"
    if kind is uuid.UUID:
        return "id"
    return {str: "text", int: "whole number", float: "number", bool: "true|false"}.get(
        kind, getattr(kind, "__name__", str(kind))
    )


def _limit(field: Any) -> str:
    """The longest text a field takes, so a model learns it before it is refused."""
    longest = next((m.max_length for m in field.metadata if hasattr(m, "max_length")), None)
    return (
        f" (at most {longest} characters)"
        if longest and field.annotation in (str, str | None)
        else ""
    )


def _key(env: Env, *more: object) -> str:
    return ":".join(["task", str(env.task.id), str(env.turn), *map(str, more)])


def _no_secret(env: Env, text: str) -> None:
    token = env.run.world_token if env.run else None
    if token and token in text:
        raise ToolError("That text contains a secret of this system. It was not saved.")


async def _prospect(env: Env, ref: str | None = None) -> Prospect:
    """The team a tool acts on. A task about one team can touch only that team."""
    if env.prospect is not None:
        if ref and ref != env.prospect.external_ref:
            raise ToolError(f"This task is about {env.prospect.external_ref}, not {ref}.")
        return env.prospect
    if not ref:
        raise ToolError("Name the prospect by its ref.")
    found = await env.db.scalar(
        select(Prospect).where(Prospect.owner_id == env.owner_id, Prospect.external_ref == ref)
    )
    if found is None:
        raise ToolError(f"No prospect with ref {ref} is on the list.")
    return found


async def _person(env: Env, ref: str | None) -> Person:
    prospect = await _prospect(env)
    if ref is None and env.person is not None:
        return env.person
    query = select(Person).where(Person.owner_id == env.owner_id, Person.prospect_id == prospect.id)
    if ref is not None:
        query = query.where(Person.external_ref == ref)
    person = await env.db.scalar(query.order_by(Person.created_at).limit(1))
    if person is None:
        raise ToolError("No such person in this team.")
    return person


# --- reading --------------------------------------------------------------------------


class ReadPipeline(Args):
    state: PipelineState | None = None


async def read_pipeline(env: Env, args: ReadPipeline) -> dict[str, Any]:
    query = (
        select(Prospect.external_ref, Prospect.name, PipelineEntry)
        .join(PipelineEntry, PipelineEntry.prospect_id == Prospect.id)
        .where(Prospect.owner_id == env.owner_id)
        .order_by(PipelineEntry.state_changed_at.desc())
        .limit(60)
    )
    if args.state is not None:
        query = query.where(PipelineEntry.state == args.state)
    return {
        "prospects": [
            {
                "ref": ref,
                "name": name,
                "state": entry.state.value,
                "reason": entry.reason[:200],
                "next": entry.next_action,
            }
            for ref, name, entry in (await env.db.execute(query)).all()
        ]
    }


class ReadMemory(Args):
    scope: MemoryScope
    subject_ref: str | None = Field(default=None, max_length=200)


async def read_memory(env: Env, args: ReadMemory) -> dict[str, Any]:
    if args.scope not in env.agent.memory.reads:
        raise ToolError(f"This agent may not read {args.scope.value} memory.")
    where = [
        MemoryEntry.owner_id == env.owner_id,
        MemoryEntry.scope == args.scope,
        MemoryEntry.replaced_at.is_(None),
        MemoryEntry.forgotten_at.is_(None),
    ]
    subject = args.subject_ref
    if args.scope is MemoryScope.PROSPECT and env.prospect is not None:
        subject = env.prospect.external_ref  # one team's task reads one team's memory
    if subject:
        where.append(MemoryEntry.subject_ref == subject)
    rows = list(
        await env.db.scalars(
            select(MemoryEntry).where(*where).order_by(MemoryEntry.observed_at.desc()).limit(200)
        )
    )
    rows.sort(
        key=lambda e: context.memory_score(e.importance, e.observed_at, env.now), reverse=True
    )
    return {
        "entries": [
            {"id": str(e.id), "kind": e.kind, "importance": e.importance, "content": e.content}
            for e in rows[:20]
        ]
    }


class NoArgs(Args):
    pass


async def read_product(env: Env, args: NoArgs) -> dict[str, Any]:
    return {"product": await context._product_entry(env)}


class ReadSource(Args):
    prospect_ref: str | None = Field(default=None, max_length=200)


async def read_source(env: Env, args: ReadSource) -> dict[str, Any]:
    prospect = await _prospect(env, args.prospect_ref)
    return {"source": "the market's record", "ref": prospect.external_ref, "data": prospect.profile}


async def read_order_status(env: Env, args: NoArgs) -> dict[str, Any]:
    return {"orders": await context._order_status(env)}


# --- memory, plans, forecasts ---------------------------------------------------------


class WriteMemory(Args):
    scope: MemoryScope
    kind: str = Field(default="fact", pattern=r"^[a-z][a-z_]{0,31}$")
    content: str = Field(min_length=3, max_length=1_000)
    importance: int = Field(default=5, ge=1, le=10)
    subject_ref: str | None = Field(default=None, max_length=200)
    replaces: uuid.UUID | None = None


async def write_memory(env: Env, args: WriteMemory) -> dict[str, Any]:
    if args.scope not in env.agent.memory.writes:
        raise ToolError(f"This agent may not write {args.scope.value} memory.")
    _no_secret(env, args.content)
    if args.scope is MemoryScope.PROSPECT:
        # A task about one team files under that team, whatever name the agent
        # gave (a real model named the person instead, and lost a turn to it).
        team = env.prospect or await _prospect(env, args.subject_ref)
        subject = team.external_ref
    else:
        subject = args.subject_ref or env.owner_id
    source = f"{env.agent.id}:{_key(env, args.content[:24])}"[:200]
    known = await env.db.scalar(
        select(MemoryEntry.id).where(
            MemoryEntry.owner_id == env.owner_id, MemoryEntry.source == source
        )
    )
    if known is not None:
        return {"saved": True, "id": str(known), "repeat": True}
    entry = MemoryEntry(
        owner_id=env.owner_id,
        scope=args.scope,
        subject_ref=subject,
        kind=args.kind,
        content=args.content,
        source=source,
        importance=args.importance,
        observed_at=env.now,
    )
    env.db.add(entry)
    if args.replaces is not None:
        # The older entry stays in the record, marked as replaced.
        older = await env.db.get(MemoryEntry, args.replaces)
        if older is not None and older.owner_id == env.owner_id and older.scope is args.scope:
            older.replaced_at = env.now
            entry.replaces_id = older.id
    await env.db.flush()
    return {"saved": True, "id": str(entry.id)}


class PlanItem(Args):
    step: str = Field(min_length=2, max_length=200)
    status: Literal["todo", "doing", "done", "dropped"] = "todo"
    why: str = Field(default="", max_length=300)


class WritePlan(Args):
    """A plan at one of two levels. The third level, the single next step, is
    a task created with create_task."""

    level: Literal["campaign", "prospect"]
    prospect_ref: str | None = Field(default=None, max_length=200)
    items: list[PlanItem] = Field(min_length=1, max_length=20)
    rationale: str = Field(min_length=3, max_length=1_000)


async def write_plan(env: Env, args: WritePlan) -> dict[str, Any]:
    scope = PlanScope(args.level)
    prospect = await _prospect(env, args.prospect_ref) if scope is PlanScope.PROSPECT else None
    if env.product is None:
        raise ToolError("There is no product to plan for.")
    same = [
        Plan.owner_id == env.owner_id,
        Plan.scope == scope,
        Plan.product_id == env.product.id,
        Plan.prospect_id == (prospect.id if prospect else None)
        if prospect
        else Plan.prospect_id.is_(None),
    ]
    latest = await env.db.scalar(select(func.max(Plan.version)).where(*same))
    await env.db.execute(
        update(Plan)
        .where(*same, Plan.status == PlanStatus.ACTIVE)
        .values(status=PlanStatus.REPLACED)
    )
    plan = Plan(
        owner_id=env.owner_id,
        scope=scope,
        prospect_id=prospect.id if prospect else None,
        product_id=env.product.id,
        version=(latest or 0) + 1,
        items=[item.model_dump() for item in args.items],
        rationale=args.rationale,
        status=PlanStatus.ACTIVE,
        made_at=env.now,
    )
    env.db.add(plan)
    await env.db.flush()
    return {"saved": True, "version": plan.version}


class WriteForecast(Args):
    subject: str = Field(min_length=3, max_length=200)
    expected: dict[str, float | int | str]
    due_in_days: float = Field(gt=0, le=60)


async def write_forecast(env: Env, args: WriteForecast) -> dict[str, Any]:
    forecast = Forecast(
        owner_id=env.owner_id,
        subject=args.subject,
        expected=args.expected,
        made_at=env.now,
        due_at=env.now + timedelta(days=args.due_in_days),
    )
    env.db.add(forecast)
    await env.db.flush()
    return {"saved": True, "id": str(forecast.id)}


# --- handing work to another agent ----------------------------------------------------


class CreateTask(Args):
    kind: str = Field(pattern=r"^[a-z][a-z_]{1,40}$")
    prospect_ref: str = Field(min_length=1, max_length=200)
    person_ref: str | None = Field(default=None, max_length=200)
    note: str = Field(default="", max_length=800)
    due_in_hours: float = Field(default=0, ge=0, le=24 * 30)


# Work that only something arriving from outside may start: a reply task
# carries the reply as a form, and a planner has no reply to attach.
STARTED_BY_EVENTS_ONLY = frozenset({"reply", "rebook_call"})


def plannable_kinds(registries: Any) -> list[str]:
    return sorted(
        {
            trigger.removeprefix("task:")
            for agent in registries.agents.values()
            for trigger in agent.triggers
            if trigger.startswith("task:")
        }
        - STARTED_BY_EVENTS_ONLY
    )


async def create_task(env: Env, args: CreateTask) -> dict[str, Any]:
    if args.kind in STARTED_BY_EVENTS_ONLY:
        raise ToolError(
            f"A {args.kind} task is started only when something arrives; replies are "
            f"answered without you. The kinds you may create: "
            f"{', '.join(plannable_kinds(env.registries))}."
        )
    agent = next(
        (a.id for a in env.registries.agents.values() if f"task:{args.kind}" in a.triggers), None
    )
    if agent is None:
        kinds = sorted(
            t.removeprefix("task:")
            for a in env.registries.agents.values()
            for t in a.triggers
            if t.startswith("task:")
        )
        raise ToolError(f"No agent takes {args.kind}. The kinds are: {', '.join(kinds)}.")
    prospect = await _prospect(env, args.prospect_ref)
    closed = await env.db.scalar(
        select(func.count())
        .select_from(PipelineEntry)
        .where(
            PipelineEntry.owner_id == env.owner_id,
            PipelineEntry.prospect_id == prospect.id,
            PipelineEntry.state.in_(_CLOSED),
        )
    )
    if closed:
        raise ToolError("This team declined or asked to be left alone. It gets no task.")
    person_id = None
    if args.person_ref:
        person_id = await env.db.scalar(
            select(Person.id).where(
                Person.owner_id == env.owner_id,
                Person.prospect_id == prospect.id,
                Person.external_ref == args.person_ref,
            )
        )
        if person_id is None:
            raise ToolError(f"No person {args.person_ref} in that team.")
    # One open task of a kind per team: the count of finished ones makes the key.
    finished = await env.db.scalar(
        select(func.count())
        .select_from(Task)
        .where(
            Task.owner_id == env.owner_id,
            Task.prospect_id == prospect.id,
            Task.kind == args.kind,
            Task.status.in_((TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED)),
        )
    )
    created = await env.db.scalar(
        insert(Task)
        .values(
            id=uuid.uuid4(),
            owner_id=env.owner_id,
            kind=args.kind,
            agent=agent,
            prospect_id=prospect.id,
            person_id=person_id,
            trigger=f"task:{env.task.id}",
            dedupe_key=f"plan:{prospect.id}:{args.kind}:{finished}",
            payload={"note": args.note, "product_id": env.product.id if env.product else None},
            status=TaskStatus.QUEUED,
            due_at=env.now + timedelta(hours=args.due_in_hours),
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[Task.owner_id, Task.dedupe_key])
        .returning(Task.id)
    )
    return {"queued": created is not None, "agent": agent, "already_open": created is None}


# --- drafts for the outbox ------------------------------------------------------------


async def _into_outbox(
    env: Env, draft: Draft, key_parts: tuple[object, ...], *, product: bool = True
) -> dict[str, Any]:
    """Write the draft, run the policy check at once, and tell the agent what
    was decided, so a refused draft can be written again properly."""
    proposed = await propose(
        env.db,
        owner_id=env.owner_id,
        draft=draft,
        key_parts=key_parts,
        created_by=env.agent.id,
        now=env.now,
        product_id=env.product.id if (product and env.product) else None,
        task_id=env.task.id,
        registry_versions=env.registries.versions(
            env.owner_id,
            env.product.id if env.product and env.product.id in env.registries.products else None,
        ),
    )
    action = proposed.action
    if proposed.created or action.status is OutboxStatus.PROPOSED:
        await env.db.flush()
        await review_one(
            env.db, env.registries, action, now=env.now, mode=env.mode, run_id=env.run_id
        )
    answer: dict[str, Any] = {"status": action.status.value, "action_id": str(action.id)}
    if action.status is OutboxStatus.REFUSED:
        answer["refused_because"] = action.policy_reason
    elif action.status is OutboxStatus.WAITING_OWNER:
        answer["note"] = "It waits for the owner. Do not tell the person it is agreed."
    elif action.not_before is not None:
        answer["note"] = f"Allowed, and held until {action.not_before.isoformat()}."
    return answer


class ProposeMail(Args):
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=6_000)
    person_ref: str | None = Field(default=None, max_length=200)
    claims: list[str] = Field(default_factory=list, max_length=10)
    discount_pct: int = Field(default=0, ge=0, le=100)


def _proposer(review: Review | None) -> Callable[[Env, ProposeMail], Awaitable[dict[str, Any]]]:
    async def propose_mail(env: Env, args: ProposeMail) -> dict[str, Any]:
        person = await _person(env, args.person_ref)
        if person.contact_state is not ContactState.OK:
            raise ToolError(f"This person may not be written to ({person.contact_state.value}).")
        earlier = list(
            await env.db.scalars(
                select(OutboxAction).where(
                    OutboxAction.owner_id == env.owner_id,
                    OutboxAction.task_id == env.task.id,
                    OutboxAction.action_type == ActionType.SEND_MAIL,
                )
            )
        )
        if any(action.status is not OutboxStatus.REFUSED for action in earlier):
            raise ToolError("This task already has its message. One task, one message.")
        if len(earlier) >= MAX_DRAFTS_PER_TASK:
            raise ToolError("Two drafts were refused. Stop, and say what you could not write.")
        if review is not None:
            problems = await review(env, args.subject, args.body, tuple(args.claims))
            if problems:
                return {"status": "not_proposed", "rewrite_because": problems}
        draft = MailDraft(
            mail=OutboundMail(
                to=person.address,
                subject=args.subject,
                body=args.body,
                thread_ref=(env.task.payload or {}).get("thread_ref"),
            ),
            claims=tuple(args.claims),
            discount_pct=args.discount_pct,
        )
        answer = await _into_outbox(env, draft, (env.task.id, "mail", len(earlier)))
        if answer["status"] in (OutboxStatus.READY.value, OutboxStatus.WAITING_OWNER.value):
            await _after_outreach(env, person)
        return answer

    return propose_mail


async def _after_outreach(env: Env, person: Person) -> None:
    """Bookkeeping for a message that will go: when a follow-up comes due, if
    the owner's limits leave room for one."""
    if env.task.kind not in ("draft_first", "draft_followup") or env.product is None:
        return
    limits = env.owner.outreach_limits
    sent = await env.db.scalar(
        select(func.count())
        .select_from(OutboxAction)
        .where(
            OutboxAction.owner_id == env.owner_id,
            OutboxAction.person_id == person.id,
            OutboxAction.action_type == ActionType.SEND_MAIL,
            OutboxAction.status.in_(
                (
                    OutboxStatus.READY,
                    OutboxStatus.SENDING,
                    OutboxStatus.SENT,
                    OutboxStatus.WAITING_OWNER,
                )
            ),
            OutboxAction.proposed_at > person.last_heard_at
            if person.last_heard_at
            else OutboxAction.id.is_not(None),
        )
    )
    more = int(sent or 0) < limits.max_unanswered
    await env.db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == env.owner_id,
            PipelineEntry.prospect_id == person.prospect_id,
            PipelineEntry.product_id == env.product.id,
            PipelineEntry.state.not_in(_CLOSED),
        )
        .values(
            next_action="draft_followup" if more else None,
            next_due_at=env.now + timedelta(days=limits.min_gap_days + 1) if more else None,
        )
    )


class ProposeCall(Args):
    starts_at: datetime
    minutes: int = Field(default=30, ge=10, le=120)
    person_ref: str | None = Field(default=None, max_length=200)
    note: str = Field(default="", max_length=500)


async def propose_call(env: Env, args: ProposeCall) -> dict[str, Any]:
    person = await _person(env, args.person_ref)
    prospect = await _prospect(env)
    if args.starts_at.tzinfo is None:
        raise ToolError("Give starts_at with a time zone, for example 2027-01-12T15:00:00+00:00.")
    if env.task.kind != "rebook_call":
        # One call per person. A second request is answered with the first booking.
        booked = await env.db.scalar(
            select(Booking)
            .where(
                Booking.owner_id == env.owner_id,
                Booking.prospect_id == prospect.id,
                Booking.person_id == person.id,
                Booking.status.in_((BookingStatus.BOOKING, BookingStatus.BOOKED)),
            )
            .order_by(Booking.starts_at.desc())
            .limit(1)
        )
        if booked is not None:
            return {
                "status": "already_booked",
                "starts_at": booked.starts_at.isoformat(),
                "note": "A call with this person is already booked. Confirm that time; "
                "do not propose another.",
            }
    draft = CallDraft(
        call=CallRequest(
            prospect_ref=prospect.external_ref,
            person_ref=person.external_ref or str(person.id),
            starts_at=args.starts_at,
            minutes=args.minutes,
            note=args.note,
        )
    )
    return await _into_outbox(env, draft, (env.task.id, "call"))


class ProposeOrder(Args):
    title: str = Field(min_length=3, max_length=200)
    spec: str = Field(min_length=10, max_length=6_000)
    discount_pct: int = Field(default=0, ge=0, le=100)


async def propose_order(env: Env, args: ProposeOrder) -> dict[str, Any]:
    prospect = await _prospect(env)
    if env.product is None or env.product.offer.pilot is None:
        raise ToolError("This product has no pilot to order.")
    _no_secret(env, args.spec)
    # The price is worked out here from the product entry. The agent cannot set it.
    price = money.discounted(env.product.offer.pilot.price_usd, args.discount_pct)
    draft = OrderDraft(
        order=PilotOrder(
            prospect_ref=prospect.external_ref,
            product_id=env.product.id,
            title=args.title,
            spec=args.spec,
            price_usd=price,
        ),
        discount_pct=args.discount_pct,
    )
    # One pilot per team per product, whoever asks and however often. The one
    # exception: the delivery channel turned an order down because its price was
    # no longer the one in force. That order never existed, so it may be written
    # again at today's price, at most twice.
    turned_down = int(
        await env.db.scalar(
            select(func.count())
            .select_from(OutboxAction)
            .where(
                OutboxAction.owner_id == env.owner_id,
                OutboxAction.prospect_id == prospect.id,
                OutboxAction.product_id == env.product.id,
                OutboxAction.action_type == ActionType.SUBMIT_ORDER,
                OutboxAction.status == OutboxStatus.FAILED,
                OutboxAction.last_error.like("price_below_policy%"),
            )
        )
        or 0
    )
    again = (f"again-{min(turned_down, 2)}",) if turned_down else ()
    return await _into_outbox(env, draft, (prospect.id, env.product.id, "pilot", *again))


class RequestApproval(Args):
    kind: str = Field(pattern=r"^[a-z][a-z-]{1,40}$")
    summary: str = Field(min_length=5, max_length=500)
    details: dict[str, Any] = Field(default_factory=dict)


async def _ask(env: Env, kind: str, summary: str, details: dict[str, Any]) -> dict[str, Any]:
    _no_secret(env, summary + str(details))
    proposed = await propose(
        env.db,
        owner_id=env.owner_id,
        draft=ApprovalDraft(request=ApprovalRequest(kind=kind, summary=summary, details=details)),
        key_parts=(env.task.id, "ask", kind),
        created_by=env.agent.id,
        now=env.now,
        product_id=env.product.id if env.product else None,
        task_id=env.task.id,
    )
    action = proposed.action
    if proposed.created:
        # The question is its own subject: the owner's answer is matched to it
        # by the reference the approval service gives when it is sent.
        action.payload = {**action.payload, "for_action": str(action.id)}
        action.prospect_id = env.prospect.id if env.prospect else None
        action.person_id = env.person.id if env.person else None
        env.db.add(
            Approval(
                owner_id=env.owner_id,
                action_id=action.id,
                kind=kind,
                summary=summary,
                reason=f"Asked by the {env.agent.id} agent.",
                status=ApprovalStatus.PENDING,
                requested_at=env.now,
            )
        )
        await env.db.flush()
        await review_one(
            env.db, env.registries, action, now=env.now, mode=env.mode, run_id=env.run_id
        )
    return {
        "status": action.status.value,
        "note": "The owner has been asked. Tell the person an answer is coming; promise nothing.",
    }


async def request_approval(env: Env, args: RequestApproval) -> dict[str, Any]:
    return await _ask(env, args.kind, args.summary, args.details)


class AskOwner(Args):
    question: str = Field(min_length=5, max_length=800)


async def ask_owner(env: Env, args: AskOwner) -> dict[str, Any]:
    return await _ask(env, "unanswerable-question", args.question, {})


class CreateTasks(Args):
    tasks: list[CreateTask] = Field(min_length=1, max_length=15)


async def create_tasks(env: Env, args: CreateTasks) -> dict[str, Any]:
    """The planner's decisions for several teams in one turn. One that cannot
    be handed out is reported and leaves the others standing."""
    results = []
    for item in args.tasks:
        try:
            async with env.db.begin_nested():
                outcome = await create_task(env, item)
        except ToolError as error:
            outcome = {"error": str(error)}
        results.append({"prospect_ref": item.prospect_ref, "kind": item.kind, **outcome})
    return {"tasks": results}


class HandToOwner(Args):
    reason: str = Field(min_length=10, max_length=500)


async def hand_to_owner(env: Env, args: HandToOwner) -> dict[str, Any]:
    """This team needs the owner: something we cannot do, cannot answer or may
    not decide. The pipeline says so, with the reason, here and in the market."""
    prospect = await _prospect(env)
    _no_secret(env, args.reason)
    moved = await env.db.execute(
        update(PipelineEntry)
        .where(
            PipelineEntry.owner_id == env.owner_id,
            PipelineEntry.prospect_id == prospect.id,
            PipelineEntry.state.not_in((*_CLOSED, PipelineState.PILOT_ORDERED)),
        )
        .values(
            state=PipelineState.WITH_OWNER,
            reason=args.reason,
            state_changed_at=env.now,
            next_action=None,
            next_due_at=None,
        )
    )
    if not moved.rowcount:
        raise ToolError("This team is already closed or has ordered. It is not handed over.")
    draft = PipelineDraft(
        update=PipelineUpdate(
            prospect_ref=prospect.external_ref, state=PipelineState.WITH_OWNER, reason=args.reason
        )
    )
    return await _into_outbox(env, draft, (prospect.id, "with_owner", env.task.id))


# --- the agents' working files --------------------------------------------------------


class FilePath(Args):
    path: str = Field(min_length=2, max_length=200)


class WriteFile(FilePath):
    content: str = Field(min_length=1, max_length=8_000)


class ListFiles(Args):
    prefix: str = Field(default="", max_length=200)


def _path(path: str) -> str:
    path = path.strip().lstrip("/").lower()
    if not _PATH.match(path) or ".." in path or "//" in path:
        raise ToolError("A path is lower-case words with / between, like research/acme.md.")
    return path


async def read_file(env: Env, args: FilePath) -> dict[str, Any]:
    found = await env.db.scalar(
        select(WorkspaceFile).where(
            WorkspaceFile.owner_id == env.owner_id, WorkspaceFile.path == _path(args.path)
        )
    )
    if found is None:
        raise ToolError("No such file.")
    return {"path": found.path, "version": found.version, "content": found.content}


async def write_file(env: Env, args: WriteFile) -> dict[str, Any]:
    _no_secret(env, args.content)
    path = _path(args.path)
    version = await env.db.scalar(
        insert(WorkspaceFile)
        .values(
            id=uuid.uuid4(),
            owner_id=env.owner_id,
            path=path,
            content=args.content,
            written_by=env.agent.id,
            version=1,
            updated_at=env.now,
        )
        .on_conflict_do_update(
            index_elements=[WorkspaceFile.owner_id, WorkspaceFile.path],
            set_={
                "content": args.content,
                "written_by": env.agent.id,
                "version": WorkspaceFile.version + 1,
                "updated_at": env.now,
            },
        )
        .returning(WorkspaceFile.version)
    )
    return {"saved": True, "path": path, "version": version}


async def list_files(env: Env, args: ListFiles) -> dict[str, Any]:
    rows = await env.db.execute(
        select(WorkspaceFile.path, WorkspaceFile.written_by, WorkspaceFile.version)
        .where(
            WorkspaceFile.owner_id == env.owner_id,
            WorkspaceFile.path.startswith(args.prefix.strip().lstrip("/").lower(), autoescape=True),
        )
        .order_by(WorkspaceFile.path)
        .limit(100)
    )
    return {"files": [{"path": p, "by": by, "version": v} for p, by, v in rows.all()]}


# --- the table ------------------------------------------------------------------------


def build_tools(review: Review | None = None) -> dict[ToolName, Tool]:
    tools = [
        Tool(
            ToolName.READ_PIPELINE,
            "List prospects and where each stands.",
            ReadPipeline,
            read_pipeline,
        ),
        Tool(
            ToolName.READ_MEMORY,
            "Recall what is recorded, most important and recent first.",
            ReadMemory,
            read_memory,
        ),
        Tool(
            ToolName.READ_PRODUCT, "The product entry: price, claims, limits.", NoArgs, read_product
        ),
        Tool(ToolName.READ_SOURCE, "The market's record of this team.", ReadSource, read_source),
        Tool(
            ToolName.READ_ORDER_STATUS,
            "Where this team's pilot order stands.",
            NoArgs,
            read_order_status,
        ),
        Tool(
            ToolName.WRITE_MEMORY,
            "Save one fact. scope: prospect, system or business.",
            WriteMemory,
            write_memory,
        ),
        Tool(
            ToolName.WRITE_PLAN,
            "Write the plan for the campaign or for one prospect. It replaces the last one.",
            WritePlan,
            write_plan,
        ),
        Tool(
            ToolName.WRITE_FORECAST,
            "Record what you expect to happen and by when.",
            WriteForecast,
            write_forecast,
        ),
        Tool(
            ToolName.CREATE_TASK,
            "Hand one next step to the specialist for it.",
            CreateTask,
            create_task,
        ),
        Tool(
            ToolName.CREATE_TASKS,
            "Hand out several next steps at once, one per prospect. Each is judged on its own.",
            CreateTasks,
            create_tasks,
        ),
        Tool(
            ToolName.HAND_TO_OWNER,
            "Hand this team to the owner with the concrete business reason. Use it when "
            "they need something the product does not do or you may not decide.",
            HandToOwner,
            hand_to_owner,
        ),
        Tool(
            ToolName.PROPOSE_MAIL,
            "Draft one message to the person. It is checked before it can go.",
            ProposeMail,
            _proposer(review),
        ),
        Tool(
            ToolName.PROPOSE_CALL,
            "Propose a call between the owner and the person. The note is printed on the "
            "invitation the person sees: no price, no discount, nothing meant only for the owner.",
            ProposeCall,
            propose_call,
        ),
        Tool(
            ToolName.PROPOSE_ORDER,
            "Propose the pilot order. It always waits for the owner.",
            ProposeOrder,
            propose_order,
        ),
        Tool(
            ToolName.REQUEST_APPROVAL,
            "Ask the owner to approve something, e.g. kind discount.",
            RequestApproval,
            request_approval,
        ),
        Tool(ToolName.ASK_OWNER, "Ask the owner one specific question.", AskOwner, ask_owner),
        Tool(ToolName.READ_FILE, "Read a working file.", FilePath, read_file),
        Tool(ToolName.WRITE_FILE, "Write a working file (your own notes).", WriteFile, write_file),
        Tool(ToolName.LIST_FILES, "List working files.", ListFiles, list_files),
    ]
    return {tool.name: tool for tool in tools}

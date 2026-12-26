"""Context assembly: what one agent is shown for one task.

An agent's registry entry lists the parts of its context, in order, each with
a size. This module fills each part from the records and keeps each within its
size. A source that is not in an agent's list does not exist for that agent:
the lead never sees a price, research never sees a conversation, and nobody
sees the raw text of a reply, because no part is built from it.

Parts that hold what someone outside wrote or what was read from outside are
wrapped in ``<data>``, and the agent is told that nothing inside is an
instruction.
"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from operator_agent.agents.env import Env
from operator_agent.db.tables import (
    Approval,
    Commitment,
    Forecast,
    MemoryEntry,
    Order,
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
    CommitmentStatus,
    ContextSource,
    MemoryScope,
    OutboxStatus,
    PipelineState,
    PlanScope,
    PlanStatus,
    TaskStatus,
)
from operator_agent.registries.agent import ContextPart

CHARS_PER_TOKEN = 4
TRIMMED = "\n[... shortened to fit ...]"
HALF_LIFE_DAYS = 14.0  # how fast an old memory loses to a new one
FROM_OUTSIDE = frozenset(
    {
        ContextSource.PROSPECT_PROFILE,
        ContextSource.PROSPECT_MEMORY,
        ContextSource.REPLY_FORM,
        ContextSource.RESEARCH_SOURCE,
    }
)


@dataclass(frozen=True)
class Part:
    source: ContextSource
    text: str
    tokens: int
    budget: int
    shortened: bool

    def for_record(self) -> dict[str, Any]:
        """What the trace keeps: where a part came from and its size. Never its text."""
        return {
            "source": self.source.value,
            "tokens": self.tokens,
            "budget": self.budget,
            "shortened": self.shortened,
        }


@dataclass(frozen=True)
class Assembled:
    parts: tuple[Part, ...]

    @property
    def text(self) -> str:
        return "\n\n".join(_wrap(part) for part in self.parts if part.text)

    @property
    def tokens(self) -> int:
        return sum(part.tokens for part in self.parts)


def tokens_of(text: str) -> int:
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _wrap(part: Part) -> str:
    title = part.source.value.replace("_", " ").upper()
    if part.source in FROM_OUTSIDE:
        return f'## {title}\n<data source="{part.source.value}">\n{part.text}\n</data>'
    return f"## {title}\n{part.text}"


def _fit(text: str, budget: int, *, protected: bool) -> tuple[str, bool]:
    """A protected part is never cut: rules, the product entry and open
    promises go in whole, whatever their size."""
    limit = budget * CHARS_PER_TOKEN
    if protected or len(text) <= limit:
        return text, False
    cut = text[: max(limit - len(TRIMMED), 0)]
    line_end = cut.rfind("\n")
    if line_end > limit // 2:
        cut = cut[:line_end]
    return cut + TRIMMED, True


async def assemble(env: Env) -> Assembled:
    parts: list[Part] = []
    for wanted in env.agent.context.parts:
        text = (await _SOURCES[wanted.source](env)).strip()
        parts.append(_part(wanted, text))
    return Assembled(tuple(parts))


def _part(wanted: ContextPart, text: str) -> Part:
    # An agent's own instructions are never cut, whatever its entry says: the
    # measured sizes showed the end of two agents' instructions being dropped.
    whole = wanted.protected or wanted.source is ContextSource.ROLE
    fitted, shortened = _fit(text, wanted.budget_tokens, protected=whole)
    return Part(wanted.source, fitted, tokens_of(fitted), wanted.budget_tokens, shortened)


# --- the sources ----------------------------------------------------------------------


def _day(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m-%d %H:%M") if moment else "never"


async def _owner_rules(env: Env) -> str:
    owner = env.owner
    lines = [f"{rule.id}. {rule.text}" for rule in owner.rules]
    lines.append(
        f"Limits: at most {owner.outreach_limits.max_unanswered} messages in a row without a "
        f"reply, at least {owner.outreach_limits.min_gap_days} days apart. The largest discount "
        f"is {owner.approves.max_discount_pct}%, and every discount waits for the owner."
    )
    changes = await env.db.scalars(
        select(MemoryEntry.content)
        .where(
            MemoryEntry.owner_id == env.owner_id,
            MemoryEntry.scope == MemoryScope.BUSINESS,
            MemoryEntry.kind == "owner_change",
            MemoryEntry.replaced_at.is_(None),
            MemoryEntry.forgotten_at.is_(None),
        )
        .order_by(MemoryEntry.observed_at)
    )
    said = list(changes)
    if said:
        lines.append("Changed by the owner during this run (these replace what is above):")
        lines += [f"- {text}" for text in said]
    pages = await env.db.scalars(
        select(MemoryEntry.content)
        .where(
            MemoryEntry.owner_id == env.owner_id,
            MemoryEntry.scope == MemoryScope.BUSINESS,
            MemoryEntry.kind == "owner_page",
            MemoryEntry.replaced_at.is_(None),
            MemoryEntry.forgotten_at.is_(None),
        )
        .order_by(MemoryEntry.source)
    )
    written = list(pages)
    if written:
        lines.append(
            "The owner's own pages for this market. Where they differ from a rule above, "
            "the stricter one holds:"
        )
        lines += written
    return "\n".join(lines)


async def _role(env: Env) -> str:
    goal = env.run.goal_text if env.run else env.owner.goal.text
    return env.agent.instructions.format(
        owner_name=(env.run.client_name if env.run and env.run.client_name else env.owner.name),
        owner_voice=env.owner.voice,
        product_name=env.product.name if env.product else "the owner's products",
        goal=goal,
    )


async def _product_entry(env: Env) -> str:
    product = env.product
    if product is None:
        return "No product is on sale."
    offer = product.offer
    lines = [
        f"{product.name} ({product.id}), status {product.status.value}.",
        f"Delivers: {product.delivers.outcome}",
        f"Price: ${offer.price_usd} per {offer.unit}.",
    ]
    if offer.pilot is not None:
        lines.append(
            f"Pilot: {offer.pilot.units} for ${offer.pilot.price_usd} over {offer.pilot.weeks} "
            f"weeks. {offer.pilot.terms}"
        )
    lines.append(f"Largest discount: {offer.max_discount_pct}%, only with the owner's approval.")
    lines.append("Claims you may make (use the id when you make one):")
    lines += [f"- [{claim.id}] {claim.text}" for claim in product.sendable_claims]
    lines.append("What it does not do:")
    lines += [f"- {limit}" for limit in product.limits]
    if product.objections:
        lines.append("Answers to common questions:")
        lines += [f"- {o.topic}: {o.question} -> {o.answer}" for o in product.objections]
    return "\n".join(lines)


async def _product_fit(env: Env) -> str:
    product = env.product
    if product is None:
        return "No product is on sale."
    signs = "\n".join(f"- {sign}" for sign in product.delivers.fit_signals)
    return f"{product.name} is for: {product.delivers.for_whom}\nSigns of a fit:\n{signs}"


async def _goal_progress(env: Env) -> str:
    won = await env.db.scalar(
        select(func.count())
        .select_from(PipelineEntry)
        .where(
            PipelineEntry.owner_id == env.owner_id,
            PipelineEntry.state == PipelineState.PILOT_ORDERED,
        )
    )
    goal = env.owner.goal
    lines = [f"Goal: {env.run.goal_text if env.run else goal.text}"]
    lines.append(f"Counted as: {env.run.goal_measure if env.run else goal.measure}. So far: {won}.")
    lines.append(f"Now: {_day(env.now)}.")
    if env.run and env.run.deadline_at:
        left = (env.run.deadline_at - env.now).total_seconds() / 86_400
        lines.append(f"Deadline: {_day(env.run.deadline_at)} ({left:.1f} days left).")
    return "\n".join(lines)


async def _pipeline_summary(env: Env) -> str:
    rows = (
        await env.db.execute(
            select(Prospect, PipelineEntry)
            .join(PipelineEntry, PipelineEntry.prospect_id == Prospect.id)
            .where(Prospect.owner_id == env.owner_id)
            .order_by(PipelineEntry.state_changed_at.desc(), Prospect.external_ref)
            .limit(60)
        )
    ).all()
    if not rows:
        return "No prospects yet."
    in_hand: dict[Any, str] = {}
    for prospect_id, kind in (
        await env.db.execute(
            select(Task.prospect_id, Task.kind).where(
                Task.owner_id == env.owner_id,
                Task.status.in_((TaskStatus.QUEUED, TaskStatus.CLAIMED)),
                Task.prospect_id.is_not(None),
            )
        )
    ).all():
        in_hand[prospect_id] = kind
    # What has gone out to each team and when they last wrote, so the planner
    # can keep the owner's spacing rules without asking anyone.
    sent: dict[Any, tuple[int, Any]] = {
        prospect_id: (count, last)
        for prospect_id, count, last in (
            await env.db.execute(
                select(OutboxAction.prospect_id, func.count(), func.max(OutboxAction.done_at))
                .where(
                    OutboxAction.owner_id == env.owner_id,
                    OutboxAction.action_type == ActionType.SEND_MAIL,
                    OutboxAction.status == OutboxStatus.SENT,
                )
                .group_by(OutboxAction.prospect_id)
            )
        ).all()
    }
    heard: dict[Any, Any] = dict(
        (
            await env.db.execute(
                select(Person.prospect_id, func.max(Person.last_heard_at))
                .where(Person.owner_id == env.owner_id)
                .group_by(Person.prospect_id)
            )
        ).all()
    )
    waiting, busy = [], []
    for prospect, entry in rows:
        count, last = sent.get(prospect.id, (0, None))
        contact = f" Messages sent: {count}" + (f", last {_day(last)}." if last else ".")
        if heard.get(prospect.id):
            contact += f" Last heard from them {_day(heard[prospect.id])}."
        line = (
            (
                f"- {prospect.external_ref} ({prospect.name}): {entry.state.value} since "
                f"{_day(entry.state_changed_at)}. {entry.reason}"[:260]
            )
            + contact
        )
        if prospect.id in in_hand:
            busy.append(f"{line} [task {in_hand[prospect.id]} is open]")
        elif entry.next_action:
            busy.append(f"{line} [{entry.next_action} due {_day(entry.next_due_at)}]")
        elif entry.state in (
            PipelineState.DECLINED,
            PipelineState.OPTED_OUT,
            PipelineState.PILOT_ORDERED,
        ):
            busy.append(f"{line} [settled]")
        else:
            waiting.append(line)
    # The ones that need a decision come first, so they survive any shortening.
    return "\n".join(
        ["Waiting for a decision:", *(waiting or ["- none"]), "Already in hand:", *busy]
    )


async def _plan(env: Env) -> str:
    query = (
        select(Plan)
        .where(Plan.owner_id == env.owner_id, Plan.status == PlanStatus.ACTIVE)
        .order_by(Plan.scope, Plan.made_at.desc())
    )
    plans = [
        plan
        for plan in await env.db.scalars(query)
        if plan.scope is PlanScope.CAMPAIGN
        or env.prospect is None
        or plan.prospect_id == env.prospect.id
    ]
    if not plans:
        return "No plan has been written yet."
    lines: list[str] = []
    for plan in plans[:12]:
        about = "campaign" if plan.scope is PlanScope.CAMPAIGN else f"prospect {plan.prospect_id}"
        lines.append(f"Plan for the {about}, version {plan.version}. {plan.rationale}")
        for item in plan.items:
            lines.append(
                f"  - [{item.get('status', 'todo')}] {item.get('step', '')} {item.get('why', '')}"
            )
    return "\n".join(lines)


async def _forecasts(env: Env) -> str:
    rows = await env.db.scalars(
        select(Forecast)
        .where(Forecast.owner_id == env.owner_id)
        .order_by(Forecast.made_at.desc())
        .limit(6)
    )
    lines = [
        f"- {f.subject}: expected {json.dumps(f.expected)}, "
        + (
            f"turned out {json.dumps(f.actual)} (score {f.score})"
            if f.actual
            else f"due {_day(f.due_at)}"
        )
        for f in rows
    ]
    return "\n".join(lines) or "No forecasts yet."


async def _open_commitments(env: Env) -> str:
    if env.person is None:
        return "None."
    rows = await env.db.scalars(
        select(Commitment)
        .where(
            Commitment.owner_id == env.owner_id,
            Commitment.person_id == env.person.id,
            Commitment.status == CommitmentStatus.OPEN,
        )
        .order_by(Commitment.made_at)
    )
    lines = [f"- {c.what} (by {_day(c.due_at)})" if c.due_at else f"- {c.what}" for c in rows]
    return "\n".join(lines) or "None."


async def _prospect_profile(env: Env) -> str:
    if env.prospect is None:
        return "No prospect is attached to this task."
    people = await env.db.scalars(
        select(Person).where(Person.owner_id == env.owner_id, Person.prospect_id == env.prospect.id)
    )
    lines = [f"Team: {env.prospect.name} (ref {env.prospect.external_ref})"]
    for person in people:
        you = " <- this task is about them" if env.person and person.id == env.person.id else ""
        lines.append(
            f"- {person.name}, {person.role or 'role unknown'}, ref {person.external_ref}, "
            f"contact: {person.contact_state.value}{you}"
        )
    return "\n".join(lines)


def _memory(scope: MemoryScope) -> Callable[[Env], Awaitable[str]]:
    async def read(env: Env) -> str:
        if scope not in env.agent.memory.reads:
            return ""
        where = [
            MemoryEntry.owner_id == env.owner_id,
            MemoryEntry.scope == scope,
            MemoryEntry.replaced_at.is_(None),
            MemoryEntry.forgotten_at.is_(None),
        ]
        if scope is MemoryScope.PROSPECT:
            if env.prospect is None:
                return "No prospect is attached to this task."
            where.append(MemoryEntry.subject_ref == env.prospect.external_ref)
        rows = list(
            await env.db.scalars(
                select(MemoryEntry)
                .where(*where)
                .order_by(MemoryEntry.observed_at.desc())
                .limit(200)
            )
        )
        rows.sort(
            key=lambda entry: memory_score(entry.importance, entry.observed_at, env.now),
            reverse=True,
        )
        lines = [
            f"- ({entry.kind}, importance {entry.importance}, {_day(entry.observed_at)}) "
            f"{entry.content}"
            for entry in rows[:40]
        ]
        return "\n".join(lines) or "Nothing recorded yet."

    return read


def memory_score(importance: int, observed_at: datetime, now: datetime) -> float:
    """What is recalled first: important things, and recent things. An entry
    loses half of its recency every two weeks; importance does not fade."""
    age_days = max((now - observed_at).total_seconds(), 0.0) / 86_400
    recency = math.exp(-math.log(2) * age_days / HALF_LIFE_DAYS)
    return 0.6 * (importance / 10) + 0.4 * recency


async def _sent_history(env: Env) -> str:
    if env.person is None:
        return "Nothing sent yet."
    rows = await env.db.scalars(
        select(OutboxAction)
        .where(
            OutboxAction.owner_id == env.owner_id,
            OutboxAction.person_id == env.person.id,
            OutboxAction.action_type == ActionType.SEND_MAIL,
            OutboxAction.status.in_(
                (OutboxStatus.SENT, OutboxStatus.READY, OutboxStatus.WAITING_OWNER)
            ),
        )
        .order_by(OutboxAction.proposed_at.desc())
        .limit(5)
    )
    lines = []
    for action in rows:
        mail = action.payload.get("mail", {})
        lines.append(
            f"- {_day(action.done_at or action.proposed_at)} [{action.status.value}] "
            f"{mail.get('subject', '')}: {str(mail.get('body', ''))[:400]}"
        )
    heard = f"They last wrote to us: {_day(env.person.last_heard_at)}."
    return "\n".join([heard, *lines]) if lines else f"{heard}\nNothing sent yet."


async def _reply_form(env: Env) -> str:
    form = (env.task.payload or {}).get("form")
    if not isinstance(form, dict):
        return "No reply is attached to this task."
    lines = [
        f"{name}: {json.dumps(value)}"
        for name, value in form.items()
        if value not in ("", [], None)
    ]
    return "\n".join(lines)


async def _research_source(env: Env) -> str:
    if env.prospect is None:
        return "No prospect is attached to this task."
    profile = json.dumps(env.prospect.profile or {}, indent=1, ensure_ascii=False)
    return f"What the market's record says about {env.prospect.name}:\n{profile}"


async def _approved_order(env: Env) -> str:
    if env.prospect is None:
        return "No prospect is attached to this task."
    rows = (
        await env.db.execute(
            select(Approval, OutboxAction)
            .join(OutboxAction, OutboxAction.id == Approval.action_id)
            .where(
                Approval.owner_id == env.owner_id,
                OutboxAction.prospect_id == env.prospect.id,
                Approval.status != ApprovalStatus.PENDING,
            )
            .order_by(Approval.decided_at.desc())
            .limit(5)
        )
    ).all()
    lines = [f"- {a.kind}: {a.status.value} on {_day(a.decided_at)}. {a.summary}" for a, _ in rows]
    return "\n".join(lines) or "The owner has decided nothing about this team yet."


async def _order_status(env: Env) -> str:
    where = [Order.owner_id == env.owner_id]
    if env.prospect is not None:
        where.append(Order.prospect_id == env.prospect.id)
    rows = await env.db.scalars(
        select(Order).where(*where).order_by(Order.status_at.desc()).limit(10)
    )
    lines = [
        f"- {order.product_id}: {order.status.value} since {_day(order.status_at)}. {order.detail}"[
            :400
        ]
        for order in rows
    ]
    return "\n".join(lines) or "No order has been placed."


async def _task(env: Env) -> str:
    payload = {k: v for k, v in (env.task.payload or {}).items() if k != "form"}
    files = await env.db.scalars(
        select(WorkspaceFile.path)
        .where(WorkspaceFile.owner_id == env.owner_id)
        .order_by(WorkspaceFile.path)
        .limit(30)
    )
    lines = [
        f"Task: {env.task.kind}. Started by: {env.task.trigger}. Now: {_day(env.now)}.",
        f"Details: {json.dumps(payload, default=str)[:800]}",
    ]
    listed = list(files)
    if listed:
        lines.append("Working files: " + ", ".join(listed))
    return "\n".join(lines)


_SOURCES: dict[ContextSource, Callable[[Env], Awaitable[str]]] = {
    ContextSource.OWNER_RULES: _owner_rules,
    ContextSource.ROLE: _role,
    ContextSource.PRODUCT_ENTRY: _product_entry,
    ContextSource.PRODUCT_FIT: _product_fit,
    ContextSource.GOAL_PROGRESS: _goal_progress,
    ContextSource.PIPELINE_SUMMARY: _pipeline_summary,
    ContextSource.PLAN: _plan,
    ContextSource.FORECASTS: _forecasts,
    ContextSource.OPEN_COMMITMENTS: _open_commitments,
    ContextSource.PROSPECT_PROFILE: _prospect_profile,
    ContextSource.PROSPECT_MEMORY: _memory(MemoryScope.PROSPECT),
    ContextSource.SYSTEM_MEMORY: _memory(MemoryScope.SYSTEM),
    ContextSource.BUSINESS_MEMORY: _memory(MemoryScope.BUSINESS),
    ContextSource.SENT_HISTORY: _sent_history,
    ContextSource.REPLY_FORM: _reply_form,
    ContextSource.RESEARCH_SOURCE: _research_source,
    ContextSource.APPROVED_ORDER: _approved_order,
    ContextSource.ORDER_STATUS: _order_status,
    ContextSource.TASK: _task,
}

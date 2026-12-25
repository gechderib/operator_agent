"""Running the policy check over what was proposed.

For each proposed action: gather the facts, ask the policy, and move the row.

    act, act_and_tell   -> ready           (the dispatcher may carry it out)
    wait_for_owner      -> waiting_owner   (an approval is opened and sent to the owner)
    never               -> refused

While the owner has paused the system nothing is reviewed: the rows stay as
they are until the owner resumes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import (
    Approval,
    Order,
    OutboxAction,
    Person,
    Prospect,
    RunSession,
    Task,
)
from operator_agent.domain.enums import (
    ActionType,
    ApprovalStatus,
    Mode,
    OrderStatus,
    OutboxStatus,
    PolicyTier,
    ToolName,
)
from operator_agent.domain.shapes import ApprovalRequest
from operator_agent.outbox import control, effective, trace
from operator_agent.outbox.drafts import ApprovalDraft, Draft, MailDraft, OrderDraft, read_draft
from operator_agent.outbox.policy import Facts, Recipient, Verdict, check
from operator_agent.outbox.propose import propose
from operator_agent.registries import Product, Registries

# Which tool an agent must hold to have proposed each kind of action.
TOOL_FOR: dict[ActionType, ToolName | None] = {
    ActionType.SEND_MAIL: ToolName.PROPOSE_MAIL,
    ActionType.BOOK_CALL: ToolName.PROPOSE_CALL,
    ActionType.SUBMIT_ORDER: ToolName.PROPOSE_ORDER,
    ActionType.REQUEST_APPROVAL: ToolName.REQUEST_APPROVAL,
    ActionType.UPDATE_PIPELINE: None,  # the system's own bookkeeping
}
_COUNTS_AS_SENT = (OutboxStatus.SENT, OutboxStatus.SENDING, OutboxStatus.READY)
_OPEN_ORDERS = (OrderStatus.PLACING, OrderStatus.PLACED, OrderStatus.IN_PROGRESS)
SYSTEM = "system"


@dataclass(frozen=True)
class Reviewed:
    action_id: object
    status: OutboxStatus
    verdict: Verdict


# Work that answers what the person just wrote.
_ANSWERS = ("reply", "prepare_order", "rebook_call")


async def _team_size(db: AsyncSession, action: OutboxAction) -> int | None:
    if action.prospect_id is None:
        return None
    profile = await db.scalar(select(Prospect.profile).where(Prospect.id == action.prospect_id))
    try:
        return int((profile or {}).get("size"))
    except (TypeError, ValueError):
        return None


async def _answers_them(db: AsyncSession, action: OutboxAction) -> bool:
    if action.task_id is None:
        return False
    kind = await db.scalar(select(Task.kind).where(Task.id == action.task_id))
    return kind in _ANSWERS or kind == "approval_decided"


async def _recipient(db: AsyncSession, action: OutboxAction) -> Recipient | None:
    if action.person_id is None:
        return None
    person = await db.get(Person, action.person_id)
    if person is None:
        return None
    when = func.coalesce(OutboxAction.done_at, OutboxAction.not_before, OutboxAction.proposed_at)
    earlier = [
        OutboxAction.owner_id == action.owner_id,
        OutboxAction.person_id == person.id,
        OutboxAction.action_type == ActionType.SEND_MAIL,
        OutboxAction.status.in_(_COUNTS_AS_SENT),
        OutboxAction.id != action.id,
    ]
    if person.last_heard_at is not None:
        earlier.append(when > person.last_heard_at)
    unanswered, last_sent_at = (
        await db.execute(select(func.count(), func.max(when)).where(*earlier))
    ).one()
    if action.task_id is not None:
        # An answer to what they just wrote is not a follow-up: the limits on
        # unanswered messages and on the gap between them do not apply to it.
        kind = await db.scalar(select(Task.kind).where(Task.id == action.task_id))
        if kind in _ANSWERS:
            unanswered, last_sent_at = 0, None
    return Recipient(
        contact_state=person.contact_state, unanswered=int(unanswered), last_sent_at=last_sent_at
    )


def _tool_tier(registries: Registries, action: OutboxAction) -> PolicyTier | None:
    tool = TOOL_FOR.get(action.action_type)
    if action.created_by == SYSTEM or tool is None:
        return PolicyTier.ACT
    if action.created_by not in registries.agents:
        return None
    tier = registries.tier_for(action.owner_id, action.created_by, tool)
    if tier is None and action.action_type is ActionType.REQUEST_APPROVAL:
        # A question to the owner is the same action, reached through the other tool.
        tier = registries.tier_for(action.owner_id, action.created_by, ToolName.ASK_OWNER)
    return tier


def _owner_decides_exceptions_only(
    tier: PolicyTier | None, action: OutboxAction, product: Product | None
) -> PolicyTier | None:
    """Some owners decide only exceptions: for their products an order's tool
    acts and tells. The rules on price, discount and capacity still apply."""
    if (
        tier is PolicyTier.WAIT_FOR_OWNER
        and action.action_type is ActionType.SUBMIT_ORDER
        and product is not None
        and product.offer.order_approval == "exceptions"
    ):
        return PolicyTier.ACT_AND_TELL
    return tier


async def gather_facts(
    db: AsyncSession, registries: Registries, action: OutboxAction, draft: Draft, now: datetime
) -> Facts:
    # Another owner's product is no product of this one. The entry is read with
    # the owner's changes during the run applied, so a new price counts at once.
    product = await effective.product_now(db, registries, action.owner_id, action.product_id)
    open_orders = 0
    if product is not None and action.action_type is ActionType.SUBMIT_ORDER:
        open_orders = int(
            await db.scalar(
                select(func.count())
                .select_from(Order)
                .where(
                    Order.owner_id == action.owner_id,
                    Order.product_id == product.id,
                    Order.status.in_(_OPEN_ORDERS),
                )
            )
            or 0
        )
    tokens = await db.scalars(
        select(RunSession.world_token).where(
            RunSession.owner_id == action.owner_id, RunSession.world_token.is_not(None)
        )
    )
    return Facts(
        now=now,
        source=action.source,
        tool_tier=_owner_decides_exceptions_only(_tool_tier(registries, action), action, product),
        recipient=await _recipient(db, action),
        prospect_known=action.prospect_id is not None,
        product=product,
        open_orders=open_orders,
        team_size=await _team_size(db, action),
        answers_them=await _answers_them(db, action),
        secrets=tuple(token for token in tokens if token),
    )


def _summary(action: OutboxAction, draft: Draft) -> str:
    if isinstance(draft, MailDraft):
        return f"Send to {draft.mail.to}: {draft.mail.subject}"[:500]
    if isinstance(draft, OrderDraft):
        order = draft.order
        return (
            f"Approve a pilot order for {order.prospect_ref} ({order.product_id}) at "
            f"${order.price_usd}: {order.title}"
        )[:500]
    return f"{action.action_type.value} ({action.meaning_key})"[:500]


async def _open_approval(
    db: AsyncSession, action: OutboxAction, draft: Draft, verdict: Verdict, now: datetime
) -> None:
    """Record that the owner must decide, and put the question to them through
    the outbox like any other outward action."""
    kind = verdict.approval_kind or "approval"
    summary = _summary(action, draft)
    if isinstance(draft, OrderDraft):
        why = " ".join(reason.text for reason in verdict.reasons if reason.code != "tool_tier")
        summary = f"{summary}. {why}"[:500]
    db.add(
        Approval(
            owner_id=action.owner_id,
            action_id=action.id,
            kind=kind,
            summary=summary,
            reason=verdict.text,
            status=ApprovalStatus.PENDING,
            requested_at=now,
        )
    )
    await propose(
        db,
        owner_id=action.owner_id,
        draft=ApprovalDraft(
            request=ApprovalRequest(
                kind=kind,
                summary=summary,
                details={"reason": verdict.text, "action": action.payload},
            ),
            for_action=action.id,
        ),
        key_parts=(action.id,),
        created_by=SYSTEM,
        now=now,
        product_id=action.product_id,
    )


async def review_one(
    db: AsyncSession,
    registries: Registries,
    action: OutboxAction,
    *,
    now: datetime,
    mode: Mode,
    run_id: str | None = None,
) -> Reviewed:
    try:
        draft = read_draft(action.action_type, action.payload)
    except ValueError:
        verdict = Verdict(PolicyTier.NEVER)
        action.status = OutboxStatus.REFUSED
        action.policy_tier = PolicyTier.NEVER
        action.policy_reason = "[malformed] The payload is not a valid draft."
        action.done_at = now
        return Reviewed(action.id, action.status, verdict)

    facts = await gather_facts(db, registries, action, draft, now)
    owner = await effective.owner_now(db, registries, action.owner_id)
    verdict = check(action.action_type, draft, owner, facts)

    action.policy_tier = verdict.tier
    action.policy_reason = verdict.text
    action.not_before = verdict.not_before
    if verdict.tier is PolicyTier.NEVER:
        action.status = OutboxStatus.REFUSED
        action.done_at = now
    elif verdict.tier is PolicyTier.WAIT_FOR_OWNER:
        action.status = OutboxStatus.WAITING_OWNER
        await _open_approval(db, action, draft, verdict, now)
    else:
        action.status = OutboxStatus.READY

    trace.record(
        db,
        action,
        step="policy",
        outcome={
            "tier": verdict.tier.value,
            "status": action.status.value,
            "checks": [reason.code for reason in verdict.reasons],
        },
        reason=verdict.text,
        mode=mode,
        at=now,
        run_id=run_id,
    )
    return Reviewed(action.id, action.status, verdict)


async def review_pending(
    db: AsyncSession,
    registries: Registries,
    owner_id: str,
    *,
    now: datetime,
    mode: Mode,
    limit: int = 100,
) -> list[Reviewed]:
    """Review what was proposed for one owner. Call inside a transaction."""
    if await control.paused_reason(db, owner_id) is not None:
        return []
    gate = await control.writing_gate(db, owner_id)
    done: list[Reviewed] = []
    # An approval request opened by a review is itself proposed, so go round
    # until nothing proposed is left.
    while len(done) < limit:
        actions = list(
            await db.scalars(
                select(OutboxAction)
                .where(
                    OutboxAction.owner_id == owner_id,
                    OutboxAction.status == OutboxStatus.PROPOSED,
                )
                .order_by(OutboxAction.proposed_at, OutboxAction.created_at)
                .limit(limit - len(done))
                .with_for_update(skip_locked=True)
            )
        )
        if not actions:
            break
        for action in actions:
            done.append(
                await review_one(db, registries, action, now=now, mode=mode, run_id=gate.run_id)
            )
        await db.flush()
    return done

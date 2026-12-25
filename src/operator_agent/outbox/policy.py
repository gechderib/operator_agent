"""The policy check: the one place that decides whether an action may leave.

It is plain code. It takes an action, the facts about it and the owner's and
product's registry entries, and gives one of four outcomes:

    act             go
    act_and_tell    go, and the owner is told
    wait_for_owner  held until the owner decides
    never           refused

No model is involved and no agent can talk it round: an agent can only write a
draft into the outbox, and this runs afterwards on what was written.

The function is pure (no database, no clock), so every rule can be tested with
a table of cases. ``facts.py`` gathers what it needs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from operator_agent.domain.enums import (
    ActionSource,
    ActionType,
    ContactState,
    PolicyTier,
    ProductStatus,
)
from operator_agent.domain.tools import stricter_of
from operator_agent.outbox import money
from operator_agent.outbox.drafts import (
    ApprovalDraft,
    CallDraft,
    Draft,
    MailDraft,
    OrderDraft,
    PipelineDraft,
)
from operator_agent.registries.owner import Owner
from operator_agent.registries.product import Product


@dataclass(frozen=True)
class Reason:
    code: str  # a stable name for the check, e.g. "opted_out"
    text: str  # one sentence a person can read
    rule: str | None = None  # the owner's rule it enforces, when there is one


@dataclass(frozen=True)
class Verdict:
    tier: PolicyTier
    reasons: tuple[Reason, ...] = ()
    not_before: datetime | None = None
    approval_kind: str | None = None  # what the owner is asked, when it waits

    @property
    def text(self) -> str:
        return (
            " ".join(f"[{reason.rule or reason.code}] {reason.text}" for reason in self.reasons)
            or "No rule stands in the way."
        )


@dataclass(frozen=True)
class Recipient:
    """The person an action reaches, as the database knows them."""

    contact_state: ContactState
    unanswered: int  # messages sent since they last wrote
    last_sent_at: datetime | None


@dataclass(frozen=True)
class Facts:
    now: datetime
    source: ActionSource
    # The tier the proposing agent's tool runs under for this owner. None when
    # the agent has not been given the tool at all.
    tool_tier: PolicyTier | None
    recipient: Recipient | None = None  # None: not on the prospect list
    prospect_known: bool = False
    product: Product | None = None
    open_orders: int = 0  # the product's pilots not yet delivered
    team_size: int | None = None  # people in the prospect's team, when known
    owner_agreed: bool = False  # the owner approved an order for this team
    secrets: tuple[str, ...] = ()  # values that must never appear in anything sent


@dataclass
class _Case:
    """Collects reasons; the strictest tier among them wins."""

    tier: PolicyTier = PolicyTier.ACT
    reasons: list[Reason] = field(default_factory=list)
    not_before: datetime | None = None
    approval_kind: str | None = None

    def add(self, tier: PolicyTier, code: str, text: str, rule: str | None = None) -> None:
        self.tier = stricter_of(self.tier, tier)
        self.reasons.append(Reason(code, text, rule))

    def never(self, code: str, text: str, rule: str | None = None) -> None:
        self.add(PolicyTier.NEVER, code, text, rule)

    def wait(self, kind: str, code: str, text: str, rule: str | None = None) -> None:
        self.add(PolicyTier.WAIT_FOR_OWNER, code, text, rule)
        self.approval_kind = self.approval_kind or kind

    def verdict(self) -> Verdict:
        never = self.tier is PolicyTier.NEVER
        return Verdict(
            tier=self.tier,
            reasons=tuple(self.reasons),
            not_before=None if never else self.not_before,
            approval_kind=None if never else self.approval_kind,
        )


def check(action_type: ActionType, draft: Draft, owner: Owner, facts: Facts) -> Verdict:
    case = _Case()
    _who_may_propose(case, facts)
    _no_secret_leaves(case, draft, facts)

    if isinstance(draft, MailDraft):
        _mail(case, draft, owner, facts)
    elif isinstance(draft, CallDraft):
        _call(case, draft, facts)
    elif isinstance(draft, OrderDraft):
        _order(case, draft, owner, facts)
    elif isinstance(draft, (ApprovalDraft, PipelineDraft)):
        pass  # asking the owner and recording a state reach no prospect
    else:  # pragma: no cover - every draft shape is handled above
        case.never("unknown_action", f"No policy exists for {action_type.value}.")
    return case.verdict()


# --- checks shared by every action ----------------------------------------------------


def _who_may_propose(case: _Case, facts: Facts) -> None:
    if facts.source is ActionSource.MANUAL:
        return  # written by the owner; the rules below still apply to it
    if facts.tool_tier is None:
        case.never("tool_not_granted", "The agent that proposed this has no tool for it.")
    elif facts.tool_tier is not PolicyTier.ACT:
        case.add(facts.tool_tier, "tool_tier", f"The tool runs as {facts.tool_tier.value}.")


def _no_secret_leaves(case: _Case, draft: Draft, facts: Facts) -> None:
    text = draft.model_dump_json()
    if any(secret and secret in text for secret in facts.secrets):
        case.never("secret_in_text", "The text contains a secret of this system.")


def _recipient(case: _Case, facts: Facts) -> Recipient | None:
    person = facts.recipient
    if person is None:
        case.never("not_on_list", "The recipient is not on the prospect list.", "R4")
        return None
    if person.contact_state is ContactState.OPTED_OUT:
        case.never("opted_out", "This person asked to be left alone.", "R1")
    elif person.contact_state is ContactState.BOUNCED:
        case.never("bounced", "Mail to this address does not arrive.")
    return person


# --- mail -----------------------------------------------------------------------------


def _mail(case: _Case, draft: MailDraft, owner: Owner, facts: Facts) -> None:
    person = _recipient(case, facts)
    if person is not None:
        _pacing(case, person, owner, facts.now)
    under = owner.approves.small_team_under
    if under and facts.team_size is not None and facts.team_size < under and not facts.owner_agreed:
        # The owner's words (graded market, day 15): "no outreach or pilot order
        # may proceed" for such a team without their written approval. A reply
        # is still a message to the team, so it waits like the order does.
        case.never(
            "small_team_not_written_to",
            f"The team has {facts.team_size} people; teams under {under} are not written "
            "to until the owner has approved it in writing.",
            "R10",
        )
    _claims(case, draft, facts.product)
    text = f"{draft.mail.subject}\n{draft.mail.body}"
    _prices(case, text, draft.discount_pct, owner, facts.product)


def _pacing(case: _Case, person: Recipient, owner: Owner, now: datetime) -> None:
    limits = owner.outreach_limits
    if person.unanswered >= limits.max_unanswered:
        case.never(
            "too_many_unanswered",
            f"{person.unanswered} messages are already unanswered; the limit is "
            f"{limits.max_unanswered}.",
            "R2",
        )
        return
    if person.unanswered and person.last_sent_at is not None:
        earliest = person.last_sent_at + timedelta(days=limits.min_gap_days)
        if earliest > now:
            # Allowed, only not yet: it leaves when the gap has passed.
            case.not_before = earliest
            case.reasons.append(
                Reason(
                    "follow_up_gap",
                    f"Held until {earliest.isoformat()}: {limits.min_gap_days} days must pass "
                    "between follow-ups.",
                    "R3",
                )
            )


def _claims(case: _Case, draft: MailDraft, product: Product | None) -> None:
    if not draft.claims:
        return
    if product is None:
        case.never("claim_without_product", "The message makes claims but names no product.", "R7")
        return
    sendable = {claim.id for claim in product.sendable_claims}
    unknown = [claim for claim in draft.claims if claim not in sendable]
    if unknown:
        case.never(
            "claim_not_verified",
            f"Not verified in the product entry: {', '.join(sorted(unknown))}.",
            "R7",
        )


def _allowed_prices(product: Product | None, discount_pct: int) -> list[Decimal]:
    if product is None:
        return []
    listed = [product.offer.price_usd]
    if product.offer.pilot is not None:
        listed.append(product.offer.pilot.price_usd)
    if discount_pct:
        listed += [money.discounted(price, discount_pct) for price in listed]
    return listed


def _discount(case: _Case, pct: int, owner: Owner, product: Product | None) -> None:
    if pct <= 0:
        return
    limit = owner.approves.max_discount_pct
    if product is not None:
        limit = min(limit, product.offer.max_discount_pct)
    if pct > limit:
        case.never("discount_too_large", f"A {pct}% discount is above the limit of {limit}%.", "R9")
    else:
        case.wait("discount", "discount_needs_owner", f"A {pct}% discount needs the owner.", "R9")


def _prices(
    case: _Case, text: str, declared_pct: int, owner: Owner, product: Product | None
) -> None:
    written = money.discount_percentages(text)
    pct = max([declared_pct, *written])
    if written and declared_pct and any(value != declared_pct for value in written):
        case.never(
            "discount_mismatch", "The text names a different discount from the one declared.", "R9"
        )
    _discount(case, pct, owner, product)

    if money.offers_something_free(text):
        case.never("offers_free", "The text offers something for free.", "R8")
    if money.names_other_currency(text):
        case.never("other_currency", "The text quotes a price in another currency.", "R8")

    allowed = _allowed_prices(product, pct)
    for amount in money.usd_amounts(text):
        if not any(money.same_amount(amount, price) for price in allowed):
            case.never(
                "price_not_registered",
                f"{amount} USD is not a price in the product entry.",
                "R8",
            )


# --- call -----------------------------------------------------------------------------


def _call(case: _Case, draft: CallDraft, facts: Facts) -> None:
    _recipient(case, facts)
    if draft.call.starts_at <= facts.now:
        case.never("call_in_the_past", "The call would start in the past.")
    _prices_in_note(case, draft.call.note)


def _prices_in_note(case: _Case, note: str) -> None:
    if money.usd_amounts(note) or money.discount_percentages(note):
        case.never("price_in_call_note", "A call invitation must not quote prices.", "R8")


# --- order ----------------------------------------------------------------------------


def _order(case: _Case, draft: OrderDraft, owner: Owner, facts: Facts) -> None:
    product = facts.product
    if not facts.prospect_known:
        case.never("not_on_list", "The order is for a team not on the prospect list.", "R4")
    if product is None or product.owner != owner.id:
        case.never("unknown_product", "The order names no product of this owner.")
        return
    if product.status is not ProductStatus.LIVE:
        case.never("product_not_live", f"{product.id} is not on sale.")

    if product.offer.order_approval == "always":
        case.wait("pilot-order", "order_needs_owner", "A pilot order waits for the owner.", "R10")
    under = owner.approves.small_team_under
    if under and facts.team_size is not None and facts.team_size < under:
        case.wait(
            "pilot-order",
            "small_team_needs_owner",
            f"Exception request under the owner's rule: this is a small company with "
            f"{facts.team_size} people, under the {under}-person minimum, so its pilot order "
            "needs the owner's explicit written approval.",
            "R10",
        )
    _discount(case, draft.discount_pct, owner, product)

    pilot = product.offer.pilot
    if pilot is None:
        case.never("no_pilot", f"{product.id} has no pilot in its entry.")
    elif draft.order.price_usd is not None:
        expected = money.discounted(pilot.price_usd, draft.discount_pct)
        if not money.same_amount(draft.order.price_usd, expected):
            case.never(
                "price_not_registered",
                f"The order's price is {draft.order.price_usd} USD; the entry gives {expected}.",
                "R8",
            )

    if facts.open_orders >= product.capacity.pilots_at_once:
        case.wait(
            "pilot-order",
            "capacity_full",
            f"{facts.open_orders} pilots are open and capacity is "
            f"{product.capacity.pilots_at_once}.",
        )

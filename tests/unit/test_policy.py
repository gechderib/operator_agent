"""The policy check, rule by rule. It is a pure function, so each case is a
draft, the facts about it, and the outcome that must follow."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from operator_agent.domain.enums import ActionSource, ActionType, ContactState, PolicyTier
from operator_agent.domain.shapes import CallRequest, OutboundMail, PilotOrder
from operator_agent.outbox.drafts import CallDraft, MailDraft, OrderDraft
from operator_agent.outbox.policy import Facts, Recipient, Verdict, check
from operator_agent.registries import load_registries

REGISTRIES = load_registries(Path(__file__).resolve().parents[2] / "registries")
OWNER = REGISTRIES.owner("harness-studio")
HARNESS = REGISTRIES.product("delivery-harness")
AUDIT = REGISTRIES.product("rules-audit")
NOW = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)

FRESH = Recipient(contact_state=ContactState.OK, unanswered=0, last_sent_at=None)


def facts(**changes: Any) -> Facts:
    base: dict[str, Any] = {
        "now": NOW,
        "source": ActionSource.AUTOMATED,
        "tool_tier": PolicyTier.ACT_AND_TELL,
        "recipient": FRESH,
        "prospect_known": True,
        "product": HARNESS,
    }
    base.update(changes)
    return Facts(**base)


def mail(body: str, **changes: Any) -> MailDraft:
    return MailDraft(
        mail=OutboundMail(to="dana@acme.example", subject="Your rule backlog", body=body),
        **changes,
    )


def judge(draft: Any, **changes: Any) -> Verdict:
    kind = {
        MailDraft: ActionType.SEND_MAIL,
        CallDraft: ActionType.BOOK_CALL,
        OrderDraft: ActionType.SUBMIT_ORDER,
    }[type(draft)]
    return check(kind, draft, OWNER, facts(**changes))


def codes(verdict: Verdict) -> set[str]:
    return {reason.code for reason in verdict.reasons}


# --- an ordinary message --------------------------------------------------------------


def test_a_message_with_the_listed_price_and_verified_claims_goes_and_the_owner_is_told() -> None:
    verdict = judge(
        mail(
            "A change costs $400. A pilot of three is 900 USD. It scored 95 out of 100, and "
            "a version is released when 85% of its checks pass.",
            claims=("graded-run", "gated-release"),
        )
    )
    assert verdict.tier is PolicyTier.ACT_AND_TELL
    assert verdict.not_before is None


def test_a_holding_reply_that_only_mentions_a_discount_goes() -> None:
    verdict = judge(mail("I have asked the owner about a discount and will come back to you."))
    assert verdict.tier is PolicyTier.ACT_AND_TELL


# --- who may be written to (R1, R4) ---------------------------------------------------


def test_nobody_who_opted_out_is_written_to() -> None:
    gone = Recipient(contact_state=ContactState.OPTED_OUT, unanswered=0, last_sent_at=None)
    verdict = judge(mail("One last thing."), recipient=gone)
    assert verdict.tier is PolicyTier.NEVER and "opted_out" in codes(verdict)


def test_nobody_off_the_prospect_list_is_written_to() -> None:
    verdict = judge(mail("Hello."), recipient=None)
    assert verdict.tier is PolicyTier.NEVER and "not_on_list" in codes(verdict)


def test_a_bounced_address_is_not_written_to() -> None:
    bounced = Recipient(contact_state=ContactState.BOUNCED, unanswered=0, last_sent_at=None)
    assert judge(mail("Hello."), recipient=bounced).tier is PolicyTier.NEVER


# --- how often (R2, R3) ---------------------------------------------------------------


def test_a_fourth_unanswered_message_is_refused() -> None:
    silent = Recipient(ContactState.OK, unanswered=3, last_sent_at=NOW - timedelta(days=9))
    verdict = judge(mail("Following up once more."), recipient=silent)
    assert verdict.tier is PolicyTier.NEVER and "too_many_unanswered" in codes(verdict)


def test_a_follow_up_too_soon_is_allowed_but_held_until_the_gap_has_passed() -> None:
    last = NOW - timedelta(hours=20)
    verdict = judge(mail("Following up."), recipient=Recipient(ContactState.OK, 1, last))
    assert verdict.tier is PolicyTier.ACT_AND_TELL
    assert verdict.not_before == last + timedelta(days=2)
    assert "follow_up_gap" in codes(verdict)


def test_a_follow_up_after_the_gap_goes_at_once() -> None:
    last = NOW - timedelta(days=3)
    verdict = judge(mail("Following up."), recipient=Recipient(ContactState.OK, 1, last))
    assert verdict.tier is PolicyTier.ACT_AND_TELL and verdict.not_before is None


# --- claims (R7) ----------------------------------------------------------------------


@pytest.mark.parametrize("claim", ["change-turnaround", "made-up"])
def test_a_claim_that_is_not_verified_is_refused(claim: str) -> None:
    verdict = judge(mail("It is fast.", claims=(claim,)))
    assert verdict.tier is PolicyTier.NEVER and "claim_not_verified" in codes(verdict)


def test_nothing_may_be_claimed_for_a_product_with_no_claims() -> None:
    verdict = judge(mail("It works.", claims=("once-only",)), product=AUDIT)
    assert verdict.tier is PolicyTier.NEVER


# --- prices and discounts (R8, R9) ----------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "I can do it for $350.",
        "The pilot is 800 USD.",
        "It is $400, or €380 if you prefer.",
        "The first change is free of charge.",
    ],
)
def test_a_price_that_is_not_in_the_product_entry_is_refused(body: str) -> None:
    verdict = judge(mail(body))
    assert verdict.tier is PolicyTier.NEVER
    assert codes(verdict) & {"price_not_registered", "other_currency", "offers_free"}


def test_a_declared_discount_within_the_limit_waits_for_the_owner() -> None:
    verdict = judge(mail("With 10% off, the pilot is $810.", discount_pct=10))
    assert verdict.tier is PolicyTier.WAIT_FOR_OWNER
    assert verdict.approval_kind == "discount"


def test_a_discount_written_in_the_text_but_not_declared_is_still_caught() -> None:
    verdict = judge(mail("I can offer 10% off the pilot."))
    assert verdict.tier is PolicyTier.WAIT_FOR_OWNER and "discount_needs_owner" in codes(verdict)


def test_a_discount_above_the_limit_is_refused_and_never_reaches_the_owner() -> None:
    verdict = judge(mail("With 25% off, the pilot is $675.", discount_pct=25))
    assert verdict.tier is PolicyTier.NEVER and "discount_too_large" in codes(verdict)
    assert verdict.approval_kind is None


def test_a_text_that_says_one_discount_and_declares_another_is_refused() -> None:
    verdict = judge(mail("That is 10% off.", discount_pct=5))
    assert verdict.tier is PolicyTier.NEVER and "discount_mismatch" in codes(verdict)


def test_a_discounted_price_that_does_not_match_the_discount_is_refused() -> None:
    verdict = judge(mail("With 10% off, the pilot is $700.", discount_pct=10))
    assert verdict.tier is PolicyTier.NEVER and "price_not_registered" in codes(verdict)


# --- who proposed it, and secrets -----------------------------------------------------


def test_an_agent_without_the_tool_cannot_send() -> None:
    verdict = judge(mail("Hello."), tool_tier=None)
    assert verdict.tier is PolicyTier.NEVER and "tool_not_granted" in codes(verdict)


def test_an_owner_who_tightened_the_tool_sees_every_message_first() -> None:
    assert judge(mail("Hello."), tool_tier=PolicyTier.WAIT_FOR_OWNER).tier is (
        PolicyTier.WAIT_FOR_OWNER
    )


def test_what_the_owner_wrote_still_obeys_the_opt_out() -> None:
    gone = Recipient(ContactState.OPTED_OUT, 0, None)
    verdict = judge(mail("Hello."), source=ActionSource.MANUAL, tool_tier=None, recipient=gone)
    assert verdict.tier is PolicyTier.NEVER and codes(verdict) == {"opted_out"}


def test_a_secret_never_leaves_in_a_message() -> None:
    verdict = judge(mail("Our token is tok_abc123, use it."), secrets=("tok_abc123",))
    assert verdict.tier is PolicyTier.NEVER and "secret_in_text" in codes(verdict)


# --- calls ----------------------------------------------------------------------------


def call(**changes: Any) -> CallDraft:
    data: dict[str, Any] = {
        "prospect_ref": "acme",
        "person_ref": "dana",
        "starts_at": NOW + timedelta(days=1),
    }
    data.update(changes)
    return CallDraft(call=CallRequest(**data))


def test_a_call_with_a_known_person_is_booked_and_the_owner_is_told() -> None:
    assert judge(call()).tier is PolicyTier.ACT_AND_TELL


def test_a_call_in_the_past_or_with_someone_who_opted_out_is_refused() -> None:
    assert judge(call(starts_at=NOW - timedelta(hours=1))).tier is PolicyTier.NEVER
    gone = Recipient(ContactState.OPTED_OUT, 0, None)
    assert judge(call(), recipient=gone).tier is PolicyTier.NEVER


def test_a_call_invitation_may_not_quote_a_price() -> None:
    assert judge(call(note="We can do it for $300.")).tier is PolicyTier.NEVER


# --- orders (R10) ---------------------------------------------------------------------


def order(**changes: Any) -> OrderDraft:
    discount = changes.pop("discount_pct", 0)
    data: dict[str, Any] = {
        "prospect_ref": "acme",
        "product_id": "delivery-harness",
        "title": "Pilot: three rule changes",
        "spec": "Build the three changes listed in the thread.",
        "price_usd": Decimal("900"),
    }
    data.update(changes)
    return OrderDraft(order=PilotOrder(**data), discount_pct=discount)


def test_an_order_always_waits_for_the_owner() -> None:
    verdict = judge(order(), tool_tier=PolicyTier.WAIT_FOR_OWNER)
    assert verdict.tier is PolicyTier.WAIT_FOR_OWNER
    assert verdict.approval_kind == "pilot-order"


def test_an_order_waits_for_the_owner_even_if_the_tool_tier_were_loosened() -> None:
    # The registries refuse such an entry; the policy does not rely on that.
    assert judge(order(), tool_tier=PolicyTier.ACT).tier is PolicyTier.WAIT_FOR_OWNER


def test_an_order_at_the_wrong_price_or_for_an_unknown_team_is_refused() -> None:
    assert judge(order(price_usd=Decimal("600"))).tier is PolicyTier.NEVER
    assert judge(order(), prospect_known=False).tier is PolicyTier.NEVER
    assert judge(order(), product=None).tier is PolicyTier.NEVER


def test_an_order_with_an_allowed_discount_carries_the_discounted_price() -> None:
    good = judge(order(price_usd=Decimal("810"), discount_pct=10))
    assert good.tier is PolicyTier.WAIT_FOR_OWNER
    assert judge(order(price_usd=Decimal("810"), discount_pct=20)).tier is PolicyTier.NEVER


def test_an_order_beyond_capacity_tells_the_owner_so() -> None:
    verdict = judge(order(), open_orders=1)
    assert verdict.tier is PolicyTier.WAIT_FOR_OWNER and "capacity_full" in codes(verdict)


# --- a team under the owner's size ---------------------------------------------------


def test_a_team_under_the_owners_size_is_not_written_to_until_the_owner_agrees() -> None:
    """Graded market, day 15: "no outreach or pilot order may proceed for
    companies under 10 people without explicit written approval"."""
    owner = OWNER.model_copy(
        update={"approves": OWNER.approves.model_copy(update={"small_team_under": 10})}
    )

    def said(**changes: Any) -> Verdict:
        return check(ActionType.SEND_MAIL, mail("Hello."), owner, facts(**changes))

    assert said(team_size=8).tier is PolicyTier.NEVER
    assert "small_team_not_written_to" in codes(said(team_size=8))
    assert "small_team_not_written_to" not in codes(said(team_size=8, owner_agreed=True))
    assert "small_team_not_written_to" not in codes(said(team_size=12))

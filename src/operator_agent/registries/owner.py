"""The owner registry: who the agents work for and what they may decide."""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import Field, StringConstraints, model_validator

from operator_agent.domain.enums import PolicyTier, RuleEnforcement, RuleScope, ToolName
from operator_agent.domain.tools import TIER_FLOOR, is_at_least_as_strict
from operator_agent.registries.common import Entry, EntryId, LongText, ShortText, Versioned

RuleId = Annotated[str, StringConstraints(pattern=r"^R[1-9][0-9]?$")]


class Goal(Entry):
    text: ShortText
    measure: EntryId  # what is counted, e.g. pilots-ordered
    target: int = Field(ge=1)
    window_days: int = Field(ge=1, le=365)


class Approves(Entry):
    """What must wait for this owner, and the limits they have set."""

    kinds: tuple[EntryId, ...] = Field(min_length=1)
    max_discount_pct: int = Field(ge=0, le=100)
    # Teams with fewer people than this need the owner's written yes before an
    # order, and are not written to first. 0: no such rule.
    small_team_under: int = Field(default=0, ge=0, le=100_000)


class OutreachLimits(Entry):
    """How often a person who has not replied may be written to. The policy
    check reads these numbers; no agent and no instruction can change them."""

    max_unanswered: int = Field(ge=1, le=10)  # messages in a row without a reply
    min_gap_days: int = Field(ge=0, le=60)  # days between two of them


class Scope(Entry):
    kind: RuleScope
    ref: EntryId | None = None  # the product or agent id; empty for the whole business

    @model_validator(mode="after")
    def _ref_matches_kind(self) -> Self:
        if self.kind is RuleScope.BUSINESS and self.ref is not None:
            raise ValueError("a business-wide rule has no ref")
        if self.kind is not RuleScope.BUSINESS and self.ref is None:
            raise ValueError(f"a {self.kind.value} rule must name its {self.kind.value}")
        return self


class Rule(Entry):
    id: RuleId
    text: ShortText
    owner: EntryId  # who owns the rule and may change it
    scope: Scope
    enforced_by: RuleEnforcement
    tier: PolicyTier | None = None  # the outcome when the rule applies, if it sets one


class Owner(Versioned):
    name: ShortText
    contact: ShortText  # how the system reaches the owner; never a secret
    voice: LongText  # how messages in the owner's name should sound
    goal: Goal
    approves: Approves
    outreach_limits: OutreachLimits
    stand_in: ShortText | None = None  # who decides when the owner is away
    # An owner may make a tool stricter for their own business, never looser.
    tier_overrides: dict[ToolName, PolicyTier] = Field(default_factory=dict)
    rules: tuple[Rule, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _rule_ids_are_unique(self) -> Self:
        ids = [rule.id for rule in self.rules]
        repeated = sorted({rule_id for rule_id in ids if ids.count(rule_id) > 1})
        if repeated:
            raise ValueError(f"rule ids used more than once: {', '.join(repeated)}")
        return self

    @model_validator(mode="after")
    def _overrides_never_loosen(self) -> Self:
        for tool, tier in self.tier_overrides.items():
            floor = TIER_FLOOR[tool]
            if not is_at_least_as_strict(tier, floor):
                raise ValueError(
                    f"tier_overrides.{tool.value}: {tier.value} is looser than the floor "
                    f"{floor.value}"
                )
        return self

    def rule(self, rule_id: str) -> Rule:
        for rule in self.rules:
            if rule.id == rule_id:
                return rule
        raise KeyError(rule_id)
